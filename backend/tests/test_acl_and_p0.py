"""P0 security regression tests & minimal point-check AuthN/AuthZ contract tests."""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from agent_runtime import (
    AccessDecision,
    AgentRuntimeApp,
    ApprovalDecision,
    AuthenticationError,
    AuthScope,
    ExecutionContext,
    HeaderIdentityResolver,
    Message,
    NoopAccessController,
    RiskLevel,
    ToolCall,
    tool,
)
from agent_runtime.api import approvals, state, system, threads
from agent_runtime.framework.core.config import ModelSettings, uid
from agent_runtime.infra.llm.provider import ModelNotConfiguredError, OpenAICompatibleProvider
from agent_runtime.infra.observability import ObservabilityHub
from tests._pg_harness import EchoTestModel, get_test_store, reset_test_db, validate_test_db_name





class BrokenAccessController:
    """Simulates a failing remote policy engine (OPA/IAM timeout) to verify fail-closed."""

    def check(self, scope, action, resource):
        raise RuntimeError("policy_engine_timeout")


def _make_http_app(runtime: AgentRuntimeApp, *, resolver=None) -> FastAPI:
    app = FastAPI()
    app.state.runtime = runtime
    if resolver is not None:
        app.state.identity_resolver = resolver
    v1 = APIRouter()
    for sub in (system.router, threads.router, approvals.router, state.router):
        v1.include_router(sub)
    for extension in runtime.extensions:
        for ext_router in extension.routers():
            v1.include_router(ext_router)
    app.include_router(v1, prefix="/api/v1")
    return app


class TestPluggableAclAndP0Fixes(unittest.TestCase):
    def setUp(self) -> None:
        reset_test_db()

    def test_p0_subagent_empty_intersection_denies_visibility_and_execution(self):
        async def _run():
            @tool(risk_level=RiskLevel.READ)
            async def alpha(q: str) -> str:
                return q

            @tool(risk_level=RiskLevel.READ)
            async def beta(q: str) -> str:
                return q

            app = AgentRuntimeApp(store=get_test_store(), tools=[alpha, beta])

            parent = AuthScope(user_id="u1", roles=("employee",), allowed_tools=("alpha",))
            sub = parent.narrowed(allowed_tools=("beta",), allow_write=False)
            self.assertEqual(sub.allowed_tools, ())
            self.assertEqual(app.registry.visible_specs(sub), [])

            sub_ctx = ExecutionContext(
                trace_id=uid("tr"),
                thread_id="th_sub_empty",
                request_id=uid("req"),
                auth_scope=sub,
                depth=1,
            )
            res = await app.gateway.execute_one(ToolCall("tc_1", "alpha", {"q": "hi"}), sub_ctx)
            self.assertFalse(res.ok)
            self.assertEqual(res.error_code, "permission_denied")

            zero_scope = AuthScope(user_id="u1", allowed_tools=())
            self.assertEqual(app.registry.visible_specs(zero_scope), [])
            open_scope = AuthScope(user_id="u1")
            self.assertIn("alpha", [s.name for s in app.registry.visible_specs(open_scope)])

        asyncio.run(_run())

    def test_p0_http_model_config_and_state_gating(self):
        store = get_test_store()
        obs = ObservabilityHub(store)
        model = EchoTestModel()
        model.config = ModelSettings(api_key="sk-test", mode="deepseek", model="deepseek-chat")

        runtime = AgentRuntimeApp(model=model, store=store, obs=obs)
        client = TestClient(_make_http_app(runtime))
        emp_headers = {"X-User-Id": "u_emp"}
        public = client.get("/api/v1/meta").json()["model_config"]
        self.assertTrue(public["has_api_key"])
        self.assertNotIn("api_key", public)
        self.assertEqual(client.post("/api/v1/config/model", json={}).status_code, 404)
        r_state = client.get("/api/v1/state", headers=emp_headers)
        self.assertEqual(r_state.status_code, 200)
        self.assertNotIn("knowledge_chunks", r_state.json())
        self.assertEqual(
            client.get("/api/v1/state?thread_id=th_missing_404", headers=emp_headers).status_code, 404
        )

        unconfigured = OpenAICompatibleProvider(None, obs, settings=ModelSettings(api_key=""))
        with self.assertRaises(ModelNotConfiguredError):
            asyncio.run(
                unconfigured.generate(
                    messages=[Message("user", "ping")],
                    tool_specs=[],
                    ctx=ExecutionContext(uid("tr"), uid("th"), AuthScope("u_admin"), uid("req")),
                )
            )

    def test_p0_custom_resolver_cross_user_approval_and_server_approver_id(self):
        store = get_test_store()
        obs = ObservabilityHub(store)
        writes = []

        @tool(risk_level=RiskLevel.HIGH_RISK)
        async def submit_payout(amount: int, ctx: ExecutionContext) -> str:
            writes.append((amount, ctx.auth_scope.user_id))
            return f"PAID:{amount}"

        class OneShotModel:
            def __init__(self):
                self.called = 0

            async def generate(self, *, messages, tool_specs, ctx):
                self.called += 1
                if self.called == 1:
                    return Message("assistant", "", [ToolCall("tc_pay", "submit_payout", {"amount": 900})])
                return Message("assistant", "已发放 900 元")

        class CustomerGatewayResolver:
            def resolve(self, context):
                headers = getattr(context, "headers", context) or {}
                if headers.get("X-Gateway-Token") != "trusted-token":
                    raise AuthenticationError("missing_gateway_token")
                uid_val = str(headers.get("X-User-Id") or "").strip()
                roles = tuple(r.strip() for r in str(headers.get("X-User-Roles") or "").split(",") if r.strip())
                return AuthScope(user_id=uid_val, roles=roles)

        class CustomerApprovalPolicy(NoopAccessController):
            def check(self, scope, action, resource):
                if action == "approval:decide":
                    if resource.owner_id == scope.user_id:
                        return AccessDecision(False, "self_approval_forbidden")
                    if "manager" not in scope.roles:
                        return AccessDecision(False, "manager_required")
                    return AccessDecision(True)
                return super().check(scope, action, resource)

        runtime = AgentRuntimeApp(
            model=OneShotModel(),
            store=store,
            obs=obs,
            tools=[submit_payout],
            access_controller=CustomerApprovalPolicy(),
        )
        client = TestClient(_make_http_app(runtime, resolver=CustomerGatewayResolver()))

        self.assertEqual(
            client.get("/api/v1/meta", headers={"X-User-Id": "u_alice"}).status_code,
            401,
        )

        emp_scope = AuthScope("u_alice", ("employee",))
        paused = asyncio.run(runtime.run_turn("发放 900 元", thread_id="th_pay", scope=emp_scope))
        review_id = paused["__interrupt__"][0]["review_id"]

        alice_hdr = {
            "X-Gateway-Token": "trusted-token",
            "X-User-Id": "u_alice",
            "X-User-Roles": "employee,manager",
        }
        r_self = client.post(
            f"/api/v1/approvals/{review_id}/resume/sse",
            headers=alice_hdr,
            json={"approved": True, "thread_id": "th_pay", "approver_id": "spoofed_ceo"},
        )
        self.assertEqual(r_self.status_code, 403)
        self.assertEqual(writes, [])

        boss_hdr = {
            "X-Gateway-Token": "trusted-token",
            "X-User-Id": "u_boss",
            "X-User-Roles": "manager",
        }
        wrong_thread = client.post(
            f"/api/v1/approvals/{review_id}/resume/sse", headers=boss_hdr,
            json={"approved": True, "thread_id": "other-thread"},
        )
        self.assertEqual(wrong_thread.status_code, 404)
        r_ok = client.post(
            f"/api/v1/approvals/{review_id}/resume/sse",
            headers=boss_hdr,
            json={"approved": True, "approver_id": "spoofed_ceo", "reason": "金额已核对"},
        )
        self.assertEqual(r_ok.status_code, 200)
        self.assertIn("event: done", r_ok.text)
        self.assertEqual(writes, [(900, "u_alice")])
        ticket = store.get_approval_ticket(review_id)
        self.assertIsNotNone(ticket)
        self.assertEqual(ticket.approver_id, "u_boss")
        self.assertEqual(ticket.reason, "金额已核对")
        snapshot = client.get("/api/v1/state", params={"thread_id": "th_pay"}, headers=alice_hdr).json()
        self.assertEqual(snapshot["approvals"][0]["reason"], ticket.reason)

    def test_resume_rechecks_tool_permission_and_fails_closed(self):
        async def _run():
            store = get_test_store()
            obs = ObservabilityHub(store)
            writes = []

            @tool(risk_level=RiskLevel.HIGH_RISK)
            async def wire_transfer(amount: int) -> str:
                writes.append(amount)
                return "OK"

            class WireModel:
                def __init__(self):
                    self.n = 0

                async def generate(self, *, messages, tool_specs, ctx):
                    self.n += 1
                    if self.n == 1:
                        return Message("assistant", "", [ToolCall("tc_w", "wire_transfer", {"amount": 500})])
                    return Message("assistant", "done")

            class RevocableController(NoopAccessController):
                revoked = False

                def check(self, scope, action, resource):
                    if self.revoked and action == "tool:invoke":
                        return AccessDecision(False, "revoked")
                    return super().check(scope, action, resource)

            ac = RevocableController()
            app = AgentRuntimeApp(
                model=WireModel(), store=store, obs=obs, tools=[wire_transfer], access_controller=ac
            )
            scope = AuthScope("u_alice")
            paused = await app.run_turn("转账", thread_id="th_rev", scope=scope)
            review_id = paused["__interrupt__"][0]["review_id"]

            ac.revoked = True
            res = await app.resume_approval(
                thread_id="th_rev",
                decision=ApprovalDecision(review_id=review_id, approved=True, approver_id="u_alice"),
                scope=scope,
            )
            self.assertEqual(writes, [])
            self.assertTrue(res.get("final_answer"))

            broken = BrokenAccessController()
            app_broken = AgentRuntimeApp(store=store, obs=obs, access_controller=broken)
            ctx = ExecutionContext(uid("tr"), "th_brk", scope, uid("req"))
            tool_res = await app_broken.gateway.execute_one(ToolCall("tc_b", "read", {"path": "."}), ctx)
            self.assertFalse(tool_res.ok)
            self.assertEqual(tool_res.error_code, "acl_error")

            http_client = TestClient(_make_http_app(app_broken))
            self.assertEqual(http_client.get("/api/v1/outputs/out_any").status_code, 503)
            self.assertEqual(http_client.get("/api/v1/meta").status_code, 503)

        asyncio.run(_run())

    def test_p0_pg_harness_db_guard_and_run_turn_start_failure_cleanup(self):
        for bad in ("agent_runtime", "postgres", "template0", "template1", "", "prod_db"):
            with self.assertRaises(RuntimeError):
                validate_test_db_name(bad)
        self.assertEqual(validate_test_db_name("agent_runtime_test"), "agent_runtime_test")
        self.assertEqual(validate_test_db_name("test_custom"), "test_custom")

        async def _run():
            store = get_test_store()
            app = AgentRuntimeApp(model=EchoTestModel(), store=store)
            scope = AuthScope("u_alice")

            with patch.object(store, "record_turn_start", side_effect=RuntimeError("db_write_blip")):
                with self.assertRaises(RuntimeError):
                    await app.run_turn("hello", thread_id="th_fail_start", scope=scope)

            self.assertIsNone(store.get_active_run("th_fail_start"))
            ok_turn = await app.run_turn("hello again", thread_id="th_fail_start", scope=scope)
            self.assertTrue(ok_turn["final_answer"])

        asyncio.run(_run())

    def test_p0_header_validation_sdk_approver_and_artifact_gate(self):
        async def _run():
            store = get_test_store()
            emp = AuthScope("u_emp")

            resolver = HeaderIdentityResolver()
            self.assertEqual(resolver.resolve({}).user_id, "default")
            limited = HeaderIdentityResolver(default_scope=AuthScope("default", allowed_tools=("read",), allow_write=False))
            named = limited.resolve({"X-User-Id": "alice", "X-User-Roles": "employee"})
            self.assertEqual(named, AuthScope("alice", roles=("employee",), allowed_tools=("read",), allow_write=False))
            with self.assertRaises(AuthenticationError):
                resolver.resolve({"X-User-Id": "   "})
            with self.assertRaises(AuthenticationError):
                resolver.resolve({"X-User-Id": "u1\n"})

            @tool(risk_level=RiskLevel.HIGH_RISK)
            async def approve_me(x: int) -> str:
                return f"ok:{x}"

            class OnceModel:
                def __init__(self):
                    self.i = 0

                async def generate(self, *, messages, tool_specs, ctx):
                    self.i += 1
                    if self.i == 1:
                        return Message("assistant", "", [ToolCall("tc_a1", "approve_me", {"x": 1})])
                    return Message("assistant", "done")

            class CustomArtifactAndManagerController(NoopAccessController):
                def check(self, scope, action, resource):
                    if action == "artifact:read":
                        return AccessDecision(False, "artifact_blocked")
                    if action == "approval:decide" and "manager" in scope.roles:
                        return AccessDecision(True)
                    return super().check(scope, action, resource)

            ac = CustomArtifactAndManagerController()
            app = AgentRuntimeApp(model=OnceModel(), store=store, tools=[approve_me], access_controller=ac)
            paused = await app.run_turn("approve", thread_id="th_sdk_app", scope=emp)
            rid = paused["__interrupt__"][0]["review_id"]
            mgr = AuthScope("u_real_mgr", ("manager",))
            await app.resume_approval(
                thread_id="th_sdk_app",
                decision=ApprovalDecision(review_id=rid, approved=True, approver_id="spoofed_id"),
                scope=mgr,
            )
            tkt = store.get_approval_ticket(rid)
            self.assertIsNotNone(tkt)
            self.assertEqual(tkt.approver_id, "u_real_mgr")

            ctx = ExecutionContext(uid("tr"), "th_sdk_app", emp, uid("req"))
            art_res = await app.gateway.execute_one(
                ToolCall("tc_art", "read_tool_output", {"ref_id": "out_any"}), ctx
            )
            self.assertFalse(art_res.ok)
            self.assertEqual(art_res.error_code, "permission_denied")

        asyncio.run(_run())

    def test_scoped_middleware_cannot_corrupt_context_budget_or_tool_pairs(self):
        from agent_runtime import AgentMiddleware
        from agent_runtime.framework.context.memory import ContextBudget

        async def _run():
            store = get_test_store()
            captured_messages = []

            class PiiAndHugeInjectMW(AgentMiddleware):
                name = "pii_and_huge_inject"

                async def transform_user_input(self, text, ctx):
                    return text.replace("13800138000", "[PHONE_REDACTED]")

                async def extra_context(self, latest_user_text, ctx):
                    return "超大背景材料：" + ("制度条款" * 4000)

                async def on_before_model(self, messages, ctx):
                    self.snapshot_type = type(messages)
                    captured_messages.append(messages)

            class CaptureModel:
                async def generate(self, *, messages, tool_specs, ctx):
                    return Message("assistant", f"收到({len(messages)}条)")

            mw = PiiAndHugeInjectMW()
            budget = ContextBudget(
                max_window_tokens=1600,
                reserve_output_tokens=200,
                max_extra_context_tokens=300,
            )
            app = AgentRuntimeApp(
                model=CaptureModel(),
                store=store,
                middlewares=[mw],
                budget=budget,
                system_prompt="BASE_SYSTEM_PROMPT",
            )
            res = await app.run_turn("联系我 13800138000", thread_id="th_mw_guard")
            self.assertIn("收到", res["final_answer"])
            self.assertIs(mw.snapshot_type, tuple)
            self.assertEqual(len(captured_messages), 1)
            msgs = captured_messages[0]
            self.assertEqual(msgs[0].role, "system")
            self.assertEqual(msgs[0].content, "BASE_SYSTEM_PROMPT")
            self.assertEqual(msgs[1].role, "system")
            self.assertIn("truncated for context budget", msgs[1].content)
            self.assertEqual(msgs[-1].role, "user")
            self.assertIn("[PHONE_REDACTED]", msgs[-1].content)
            self.assertNotIn("13800138000", msgs[-1].content)

        asyncio.run(_run())

    def test_message_feedback_persistence_upsert_isolation_and_delete(self):
        store = get_test_store()
        obs = ObservabilityHub(store)
        runtime = AgentRuntimeApp(model=EchoTestModel(), store=store, obs=obs)
        alice_scope = AuthScope("u_alice", ("employee",))
        ctx = ExecutionContext(
            trace_id=uid("tr"),
            thread_id="th_fb_1",
            auth_scope=alice_scope,
            request_id=uid("req"),
        )
        asyncio.run(runtime.run_turn("请帮我查一下数据", ctx=ctx))

        client = TestClient(_make_http_app(runtime))
        alice_h = {"X-User-Id": "u_alice", "X-User-Roles": "employee"}
        bob_h = {"X-User-Id": "u_bob", "X-User-Roles": "employee"}

        r_up = client.post(
            "/api/v1/threads/th_fb_1/feedback",
            headers=alice_h,
            json={"trace_id": ctx.trace_id, "rating": "up"},
        )
        self.assertEqual(r_up.status_code, 200)
        self.assertEqual(r_up.json()["feedback"]["rating"], "up")

        r1 = client.post(
            "/api/v1/threads/th_fb_1/feedback",
            headers=alice_h,
            json={"trace_id": ctx.trace_id, "rating": "down"},
        )
        self.assertEqual(r1.status_code, 200)
        fb1 = r1.json()["feedback"]
        self.assertEqual(fb1["rating"], "down")
        self.assertEqual(fb1["trace_id"], ctx.trace_id)
        self.assertIsNotNone(fb1["msg_id"])
        self.assertIn("已收到消息", fb1["answer_excerpt"])

        r2 = client.post(
            "/api/v1/threads/th_fb_1/feedback",
            headers=alice_h,
            json={"trace_id": ctx.trace_id, "rating": "down", "reason": "回答不够具体"},
        )
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["feedback"]["reason"], "回答不够具体")
        r_list = client.get("/api/v1/threads/th_fb_1/feedback", headers=alice_h)
        self.assertEqual(r_list.status_code, 200)
        self.assertEqual(len(r_list.json()["feedback"]), 1)

        r_msgs = client.get("/api/v1/threads/th_fb_1/messages", headers=alice_h)
        self.assertEqual(r_msgs.status_code, 200)
        asst_msgs = [m for m in r_msgs.json()["messages"] if m["role"] == "assistant"]
        self.assertEqual(len(asst_msgs), 1)
        self.assertEqual(asst_msgs[0]["feedback"]["rating"], "down")
        self.assertEqual(asst_msgs[0]["feedback"]["reason"], "回答不够具体")

        self.assertEqual(client.get("/api/v1/threads/th_fb_1/feedback", headers=bob_h).status_code, 404)
        self.assertEqual(
            client.post(
                "/api/v1/threads/th_fb_1/feedback",
                headers=bob_h,
                json={"trace_id": ctx.trace_id, "rating": "down"},
            ).status_code,
            404,
        )

        r_del = client.delete(f"/api/v1/threads/th_fb_1/feedback/{ctx.trace_id}", headers=alice_h)
        self.assertEqual(r_del.status_code, 200)
        self.assertTrue(r_del.json()["deleted"])
        self.assertEqual(len(client.get("/api/v1/threads/th_fb_1/feedback", headers=alice_h).json()["feedback"]), 0)

    def test_generated_report_download_is_pinned_to_the_successful_write(self):
        import hashlib
        import json
        from agent_runtime.api import chat_stream

        path = "reports/q3.md"
        def router(ctx, text, results, names):
            if results and results[-1].metadata.get("trace_id") == ctx.trace_id:
                return Message("assistant", "done")
            return Message("assistant", "", tool_calls=[ToolCall("write1", "write", {"path": path, "content": text})])

        runtime = AgentRuntimeApp(store=get_test_store(), model=EchoTestModel(router))
        app = _make_http_app(runtime)
        app.include_router(chat_stream.router, prefix="/api/v1")
        base = "/api/v1/threads/reports"
        with TestClient(app, headers={"X-User-Id": "report-owner"}) as client:
            for text in ("第一版", "第二版", "第三版"):
                response = client.post("/api/v1/chat/sse", json={"thread_id": "reports", "message": text})
                events = [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")]
                self.assertEqual(events[-1]["type"], "done")
                ref, = [e["payload"]["written_file"] for e in events if "written_file" in e["payload"]]
                self.assertEqual(ref, {"path": path, "sha256": hashlib.sha256(text.encode()).hexdigest()})

            history = client.get(base + "/messages").json()["messages"]
            pins = [m["metadata"]["written_file"] for m in history if m["role"] == "tool"]
            self.assertEqual(len(pins), 3)
            for ref, text in zip(pins, ("第一版", "第二版", "第三版")):
                download = client.get(base + "/files/download", params=ref)
                self.assertEqual((download.status_code, download.content), (200, text.encode()))
            self.assertEqual(client.get(base + "/files/download", params={"path": path}).content, "第三版".encode())
            self.assertEqual(client.delete(base + "/files", params={"path": path}).status_code, 200)
            self.assertEqual(client.get(base + "/files/download", params=pins[0]).status_code, 404)

    def test_pending_upload_cannot_restore_a_deleted_thread(self):
        import httpx
        from agent_runtime.infra.documents import parse_uploaded_document

        async def check():
            runtime = AgentRuntimeApp(store=get_test_store(), model=EchoTestModel())
            transport = httpx.ASGITransport(app=_make_http_app(runtime))
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                for recreate in (False, True):
                    entered, release = asyncio.Event(), asyncio.Event()
                    async def parse(name, raw):
                        entered.set()
                        await release.wait()
                        return parse_uploaded_document(name, raw)

                    runtime.document_parser = parse
                    tid = uid("thread")
                    base = "/api/v1/threads/" + tid
                    draft = {"thread_id": tid}
                    (await client.post("/api/v1/threads", json=draft)).raise_for_status()
                    upload = asyncio.create_task(client.post(base + "/files", files={"file": ("late.txt", b"late")}))
                    try:
                        await asyncio.wait_for(entered.wait(), 2)
                        (await client.delete(base)).raise_for_status()
                        if recreate:
                            (await client.post("/api/v1/threads", json=draft)).raise_for_status()
                    finally:
                        release.set()
                    self.assertEqual((await upload).status_code, 404)
                    files = await client.get(base + "/files")
                    if recreate:
                        self.assertEqual(files.json()["files"], [])
                    else:
                        self.assertEqual(files.status_code, 404)
                        late = await client.post(base + "/files", files={"file": ("next.txt", b"next")})
                        self.assertEqual(late.status_code, 404)

        asyncio.run(check())

    def test_upload_only_thread_and_historical_attachment_download(self):
        from agent_runtime.api import chat_stream
        model_prompts = []

        class ReadAttachment:
            async def generate(self, *, messages, **kwargs):
                if messages[-1].role == "tool":
                    return Message("assistant", messages[-1].content)
                model_prompts.append(messages[-1].content)
                return Message("assistant", "", tool_calls=[ToolCall("read1", "read", {"path": "uploads/report.txt"})])

        runtime = AgentRuntimeApp(store=get_test_store(), model=ReadAttachment())
        api = _make_http_app(runtime)
        api.include_router(chat_stream.router, prefix="/api/v1")
        base = "/api/v1/threads/documents"
        endpoint = base + "/files"
        with TestClient(api, headers={"X-User-Id": "owner"}) as client:
            client.post("/api/v1/threads", json={"thread_id": "documents"}).raise_for_status()
            def upload(content):
                res = client.post(endpoint, files={"file": ("report.txt", content)})
                res.raise_for_status()
                return res.json()["file"]
            first = upload(b"first")
            self.assertIn("documents", [t["thread_id"] for t in client.get("/api/v1/threads").json()["threads"]])
            second = upload(b"second")
            path, digest = first["logical_path"], first["sha256"]
            payload = {"thread_id": "documents", "message": "请读取附件",
                       "attachment_hashes": {path: digest}}
            self.assertIn("event: done", client.post("/api/v1/chat/sse", json=payload).text)
            history = client.get(base + "/messages").json()["messages"]
            self.assertIn("first", history[-1]["content"])
            self.assertNotIn("second", history[-1]["content"])
            msg = history[0]
            self.assertEqual(msg["content"], "请读取附件")
            self.assertIn(path, model_prompts[0])
            self.assertEqual(msg["metadata"]["attachment_hashes"], {path: digest})
            client.delete(endpoint, params={"path": path, "draft_sha256": second["sha256"]}).raise_for_status()
            download = endpoint + "/download"
            self.assertEqual(client.get(download, params={"path": path, "sha256": digest}).content, b"first")
            self.assertEqual(client.get(download, params={"path": path}).content, b"second")
            self.assertEqual(client.get(download, params={"path": path, "sha256": "0"*64}).status_code, 404)
            second_record = runtime.store.list_workspace_files("documents")[0]
            upload(b"third")
            upload(b"fourth")
            self.assertEqual(client.get(download, params={"path": path, "sha256": digest}).content, b"first")
            self.assertEqual(client.get(download, params={"path": path, "sha256": second["sha256"]}).status_code, 404)
            with self.assertRaises(FileNotFoundError):
                runtime.store.oss.get_bytes(second_record.oss_key)
            stale = client.post("/api/v1/chat/sse", json={**payload, "attachment_hashes": {path: second["sha256"]}})
            self.assertIn("所选附件版本已不可用", stale.text)
            self.assertEqual(len(model_prompts), 1)
            self.assertEqual(client.delete(endpoint, params={"path": path}).status_code, 200)
            self.assertEqual(client.get(download, params={"path": path, "sha256": digest}).status_code, 404)

    def test_workspace_policy_uses_stored_path_across_http_and_tools(self):
        from agent_runtime.infra.documents import parse_uploaded_document

        class FilePolicy(NoopAccessController):
            def check(self, scope, action, resource):
                if action.startswith("artifact:") and resource.id == "uploads/private.txt":
                    return AccessDecision(False, "private file")
                return super().check(scope, action, resource)

        store = get_test_store()
        runtime = AgentRuntimeApp(store=store, access_controller=FilePolicy())
        headers = {"X-User-Id": "alice"}
        tid = "files_by_path"
        scope = AuthScope("alice")
        store.create_thread(scope, tid, tid)
        store.write_workspace_file(tid, "uploads/private.txt", "private", actor_id="alice")
        endpoint = f"/api/v1/threads/{tid}/files"
        with TestClient(_make_http_app(runtime), headers=headers) as client:
            self.assertEqual(client.post(endpoint, files={"file": ("public.txt", b"public")}).status_code, 200)
            runtime.document_parser = lambda name, raw: parse_uploaded_document("private.txt", raw)
            self.assertEqual(client.post(endpoint, files={"file": ("renamed.txt", b"new")}).status_code, 403)
            listed = client.get(endpoint).json()["files"]
            snapshot = client.get("/api/v1/state", params={"thread_id": tid}).json()
            for files in (listed, snapshot["workspace_files"]):
                self.assertEqual([f["logical_path"] for f in files], ["uploads/public.txt"])
            path = {"path": "uploads/private.txt"}
            self.assertEqual(client.get(endpoint + "/download", params=path).status_code, 403)
            self.assertEqual(client.delete(endpoint, params=path).status_code, 403)

        async def check_tools():
            ctx = ExecutionContext(uid("tr"), tid, scope, uid("req"))
            listing = await runtime.gateway.execute_one(ToolCall("list", "read", {"path": "."}), ctx)
            self.assertIn("uploads/public.txt", listing.content)
            self.assertNotIn("private.txt", listing.content)
            result = await runtime.gateway.execute_one(
                ToolCall("write", "write", {"path": "uploads/private.txt", "content": "new"}), ctx
            )
            self.assertEqual(result.error_code, "permission_denied")
            self.assertEqual(store.read_workspace_file(tid, "uploads/private.txt")[0], "private")

        asyncio.run(check_tools())

    def test_workspace_file_upload_parse_download_and_security(self):
        import io
        import zipfile
        from docx import Document
        import openpyxl
        from pypdf import PdfWriter

        store = get_test_store()
        obs = ObservabilityHub(store)
        runtime = AgentRuntimeApp(model=EchoTestModel(), store=store, obs=obs)
        client = TestClient(_make_http_app(runtime))
        alice_h = {"X-User-Id": "u_alice", "X-User-Roles": "employee"}
        bob_h = {"X-User-Id": "u_bob", "X-User-Roles": "employee"}
        tid = "th_files_1"
        client.post("/api/v1/threads", headers=alice_h, json={"thread_id": tid}).raise_for_status()

        doc_buf = io.BytesIO()
        doc = Document()
        doc.add_paragraph("2026 华东区差旅预算说明")
        tbl = doc.add_table(rows=2, cols=2)
        tbl.cell(0, 0).text = "城市"
        tbl.cell(0, 1).text = "上限"
        tbl.cell(1, 0).text = "上海"
        tbl.cell(1, 1).text = "650元"
        doc.save(doc_buf)
        docx_bytes = doc_buf.getvalue()

        r_docx = client.post(
            f"/api/v1/threads/{tid}/files",
            headers=alice_h,
            files={"file": ("预算说明 (1).docx", docx_bytes, "application/octet-stream")},
        )
        self.assertEqual(r_docx.status_code, 200, r_docx.text)
        f_docx = r_docx.json()["file"]
        self.assertEqual(f_docx["logical_path"], "uploads/预算说明 (1).docx")
        self.assertGreater(f_docx["extracted_chars"], 10)

        xlsx_buf = io.BytesIO()
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "费用明细"
        ws.append(["月份", "超标金额"])
        ws.append(["7月", 21000])
        wb.save(xlsx_buf)
        xlsx_bytes = xlsx_buf.getvalue()

        r_xlsx = client.post(
            f"/api/v1/threads/{tid}/files",
            headers=alice_h,
            files={"file": ("q3.xlsx", xlsx_bytes, "application/octet-stream")},
        )
        self.assertEqual(r_xlsx.status_code, 200, r_xlsx.text)

        pdf_buf = io.BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        writer.write(pdf_buf)
        pdf_bytes = pdf_buf.getvalue()
        r_pdf = client.post(
            f"/api/v1/threads/{tid}/files",
            headers=alice_h,
            files={"file": ("scan.pdf", pdf_bytes, "application/pdf")},
        )
        self.assertEqual(r_pdf.status_code, 200, r_pdf.text)

        ctx = ExecutionContext(uid("tr"), tid, AuthScope("u_alice", ("employee",)), uid("req"))
        ls_out = asyncio.run(runtime.gateway.execute_one(ToolCall("tc_fls", "read", {"path": "."}), ctx))
        self.assertTrue(ls_out.ok)
        self.assertNotIn("oss_key", ls_out.content)
        self.assertIn("uploads/预算说明 (1).docx", ls_out.content)

        rd_docx = asyncio.run(
            runtime.gateway.execute_one(ToolCall("tc_f1", "read", {"path": "uploads/预算说明 (1).docx"}), ctx)
        )
        self.assertTrue(rd_docx.ok)
        self.assertIn("2026 华东区差旅预算说明", rd_docx.content)
        self.assertIn("| 上海 | 650元 |", rd_docx.content)
        self.assertIn("has_more=false", rd_docx.content)

        rd_xlsx = asyncio.run(
            runtime.gateway.execute_one(ToolCall("tc_f2", "read", {"path": "uploads/q3.xlsx"}), ctx)
        )
        self.assertTrue(rd_xlsx.ok)
        self.assertIn("[Sheet: 费用明细", rd_xlsx.content)
        self.assertIn("21000", rd_xlsx.content)

        rd_pdf = asyncio.run(
            runtime.gateway.execute_one(ToolCall("tc_f3", "read", {"path": "uploads/scan.pdf"}), ctx)
        )
        self.assertTrue(rd_pdf.ok)
        self.assertIn("扫描件", rd_pdf.content)

        r_dl = client.get(
            f"/api/v1/threads/{tid}/files/download",
            headers=alice_h,
            params={"path": "uploads/预算说明 (1).docx"},
        )
        self.assertEqual(r_dl.status_code, 200)
        self.assertEqual(r_dl.content, docx_bytes)
        self.assertEqual(r_dl.headers.get("x-content-type-options"), "nosniff")
        self.assertIn("sandbox", r_dl.headers.get("content-security-policy", ""))
        self.assertIn("filename*=UTF-8''", r_dl.headers.get("content-disposition", ""))

        store.write_workspace_file(tid, "reports/page.html", "<script>alert(1)</script>", actor_id="u_alice")
        r_html = client.get(
            f"/api/v1/threads/{tid}/files/download",
            headers=alice_h,
            params={"path": "reports/page.html"},
        )
        self.assertEqual(r_html.status_code, 200)
        self.assertEqual(r_html.headers.get("content-type"), "application/octet-stream")

        xxe_buf = io.BytesIO()
        with zipfile.ZipFile(xxe_buf, "w") as zf:
            zf.writestr("word/document.xml", '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "boom">]><w:document/>')
        r_xxe = client.post(
            f"/api/v1/threads/{tid}/files",
            headers=alice_h,
            files={"file": ("evil.docx", xxe_buf.getvalue(), "application/octet-stream")},
        )
        self.assertEqual(r_xxe.status_code, 422)

        r_fake_pdf = client.post(
            f"/api/v1/threads/{tid}/files",
            headers=alice_h,
            files={"file": ("fake.pdf", b"NOT_A_PDF", "application/pdf")},
        )
        self.assertEqual(r_fake_pdf.status_code, 422)

        r_old_xls = client.post(
            f"/api/v1/threads/{tid}/files",
            headers=alice_h,
            files={"file": ("old.xls", b"legacy", "application/vnd.ms-excel")},
        )
        self.assertEqual(r_old_xls.status_code, 422)

        self.assertEqual(client.get(f"/api/v1/threads/{tid}/files", headers=bob_h).status_code, 404)
        self.assertEqual(
            client.get(
                f"/api/v1/threads/{tid}/files/download",
                headers=bob_h,
                params={"path": "uploads/q3.xlsx"},
            ).status_code,
            404,
        )
        self.assertEqual(
            client.post(
                f"/api/v1/threads/{tid}/files",
                headers=bob_h,
                files={"file": ("hijack.txt", b"hi", "text/plain")},
            ).status_code,
            404,
        )

        self.assertTrue(store.delete_thread(AuthScope("u_alice", ("employee",)), tid))
        self.assertEqual(store.list_workspace_files(tid), [])


if __name__ == "__main__":
    unittest.main()
