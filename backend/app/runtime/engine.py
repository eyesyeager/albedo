import asyncio
import json
import time
from typing import Any, AsyncIterator, Callable

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool
from langgraph.graph import END, START, StateGraph

from app.core.errors import ApiException
from app.core.security import new_id, now_iso
from app.runtime.checkpointer import degrade_to_memory, get_checkpointer, is_checkpointer_error
from app.runtime.live_model import build_live_model, invoke_with_retry, is_retryable, map_upstream_error
from app.runtime.mcp_loader import invoke_mcp_tool
from app.runtime.prompts import render_system_prompt
from app.runtime.state import AgentState
from app.runtime.tools import build_tools, collect_tool_specs
from app.runtime.types import RuntimeRequest, RuntimeResult, ToolSpec
from app.services.audit import make_log_entry
from app.services.system_config import limit
from app.services.tool_usage import record_in_new_session, record_skill_load

# L1/L2 及 L3 资源读取属于平台级上下文注入，不占用业务工具调用预算；
# L3 脚本执行有实际副作用与资源消耗，仍按一次工具调用计数。
SKILL_CONTEXT_KINDS = frozenset({"skill", "skill_resource"})
SKILL_KINDS = frozenset({"skill", "skill_resource", "skill_script"})

SOURCE_LABELS = {
    "test_session": "测试会话",
    "standard_api": "标准 API",
    "agui": "AGUI 会话",
    "system": "系统",
}


class _Collector:
    def __init__(self) -> None:
        self.tool_events: list[dict[str, Any]] = []
        self.model_spans: list[dict[str, Any]] = []


def _tool_call_id(call: dict, index: int, *, invalid: bool = False) -> str:
    """工具调用缺 id 时生成稳定占位，保证 tools 与 model 两阶段一致。"""
    prefix = "call_invalid" if invalid else "call"
    return str(call.get("id") or "") or f"{prefix}_{index}"


def _normalize_tool_call(call: dict, index: int, *, invalid: bool = False) -> dict:
    """归一化单条工具调用：补齐 id、确保 args 是合法 JSON 对象。"""
    name = str(call.get("name") or "unknown")
    args = call.get("args")
    if not isinstance(args, dict):
        args = {"status": "error", "message": "工具调用参数不是合法 JSON，未执行"}
    return {"name": name, "args": args, "id": _tool_call_id(call, index, invalid=invalid)}


def normalize_tool_calls(message: Any) -> Any:
    """归一化工具调用，避免非法字段回传上游触发 400。

    兼容网关可能返回空 arguments、缺 id 或非对象 arguments。langchain-openai 回传
    历史消息时对这些字段缺少兜底，会导致上游报「Invalid request format」。这里统一
    补齐 id、把非对象 args 归一化为 error 字典，并把 invalid_tool_calls 合并进
    tool_calls 后清空。
    """
    if not isinstance(message, AIMessage):
        return message
    valid = list(getattr(message, "tool_calls", []) or [])
    invalid = list(getattr(message, "invalid_tool_calls", []) or [])
    if not valid and not invalid:
        return message
    normalized = [_normalize_tool_call(call, i) for i, call in enumerate(valid)]
    normalized += [_normalize_tool_call(call, i, invalid=True) for i, call in enumerate(invalid)]
    return message.model_copy(update={"tool_calls": normalized, "invalid_tool_calls": []})


class RuntimeEngine:
    """M5a-2 LangGraph 运行引擎：prepare → model → tools → finalize。

    - 快照冻结：所有配置由调用方在入图前组装，图内不读库
    - 变量注入：系统变量 → 请求变量 → 缺失校验
    - 终止条件：maxToolCalls（条件边）、maxRunSeconds（asyncio.wait_for）
    - 模型：ChatOpenAI，始终调用真实上游
    - 工具：内置工具与 MCP 均为真实执行，无离线模拟
    - checkpointer：Redis 优先、失败降级内存
    """

    def __init__(
        self,
        checkpointer: Any | None = None,
        model_factory: Callable[[dict, list[str], str], Any] | None = None,
    ) -> None:
        self._checkpointer = checkpointer
        self._model_factory = model_factory

    async def _get_checkpointer(self) -> Any:
        if self._checkpointer is None:
            self._checkpointer = await get_checkpointer()
        return self._checkpointer

    async def _degrade_checkpointer(self, exc: BaseException) -> bool:
        """checkpointer 存储层失效时降级为内存实现，返回是否已降级。"""
        if not is_checkpointer_error(exc):
            return False
        await degrade_to_memory(f"{type(exc).__name__}: {str(exc)[:160]}")
        self._checkpointer = None
        return True

    async def clear_thread(self, thread_id: str, agent_id: str = "") -> None:
        # checkpoint 键带 agent 前缀，清理时必须使用相同的命名空间。
        key = f"{agent_id}:{thread_id}" if agent_id else thread_id
        saver = await self._get_checkpointer()
        delete = getattr(saver, "adelete_thread", None)
        if delete is not None:
            try:
                await delete(key)
                return
            except Exception:  # noqa: BLE001
                pass
        storage = getattr(saver, "storage", None)
        if isinstance(storage, dict):
            for stored in [item for item in storage if str(item) == key]:
                storage.pop(stored, None)

    def _build_model(self, snapshot: dict, tools: list[BaseTool], rendered: str) -> Any:
        tool_names = [tool.name for tool in tools]
        if self._model_factory is not None:
            return self._model_factory(snapshot, tool_names, rendered)
        return build_live_model(snapshot, tool_names, rendered)

    async def _prepare_run(self, request: RuntimeRequest, *, streaming: bool, retried: bool = False) -> dict[str, Any]:
        snapshot = request.snapshot
        advanced: dict[str, Any] = snapshot.get("advanced") or {}
        max_tool_calls = max(1, min(100, int(advanced.get("maxToolCalls", 10))))
        # 运行时长必须有上界，否则会被当作上游读超时并让连接长期零输出。
        max_run_seconds = min(600.0, max(0.05, float(advanced.get("maxRunSeconds", 120))))
        keep_context = bool(advanced.get("keepContext", True))
        thread_id = request.thread_id if keep_context else f"{request.thread_id}_{request.run_id}"

        rendered, missing = render_system_prompt(snapshot, request.variables, strict=request.strict_variables)
        specs = collect_tool_specs(snapshot)
        # MCP 发现最长可达 600s 且完全不受 maxRunSeconds 约束，必须为准备阶段单独设上限。
        tools, spec_by_name = await asyncio.wait_for(build_tools(specs, snapshot), timeout=60.0)
        model = self._build_model(snapshot, tools, rendered)
        if tools and hasattr(model, "bind_tools"):
            model = model.bind_tools(tools)

        collector = _Collector()
        checkpointer = await self._get_checkpointer()
        mcp_servers = {
            str(item["id"]): item
            for item in (snapshot.get("resolvedMounts") or {}).get("mcp") or []
        }
        catalog = snapshot.get("skillCatalog") or []
        if catalog:
            # L1 清单常驻 system prompt，记录一次触发面注入。
            await record_skill_load(
                run_id=request.run_id,
                thread_id=thread_id,
                agent_id=request.agent_id,
                skill_id="*",
                version="",
                level=1,
                action="catalog",
                member="",
                status="success",
                chars=len(json.dumps(catalog, ensure_ascii=False)),
            )
        graph = self._build_graph(
            model,
            tools,
            spec_by_name,
            collector,
            checkpointer,
            mcp_servers=mcp_servers,
            auto_retry=bool(advanced.get("autoRetry", True)),
            streaming=streaming,
            run_id=request.run_id,
            thread_id=thread_id,
            agent_id=request.agent_id,
            skills={
                str(item["id"]): item
                for item in (snapshot.get("resolvedMounts") or {}).get("skill") or []
            },
        )
        # checkpoint 命名空间按智能体隔离：客户端传入的 threadId 在对外响应里保持原样，
        # 但不同智能体使用相同 threadId 时不能共享同一份历史与上下文。
        config = {"configurable": {"thread_id": f"{request.agent_id}:{thread_id}"}}
        before = None
        if keep_context:
            try:
                before = await graph.aget_state(config)
            except Exception as exc:  # noqa: BLE001
                if retried or not await self._degrade_checkpointer(exc):
                    raise
                return await self._prepare_run(request, streaming=streaming, retried=True)
        history_len = len(before.values.get("messages", [])) if before and before.values else 0

        payload: AgentState = {
            "messages": [HumanMessage(content=request.content)],
            "system_prompt": rendered,
            "tool_call_count": 0,
            "finish_reason": "stop",
            "usage": {},
            "started_at": time.time(),
            "agent_name": str(snapshot.get("name") or ""),
            "model_name": str((snapshot.get("model") or {}).get("name") or ""),
            "max_tool_calls": max_tool_calls,
            "max_run_seconds": max_run_seconds,
        }
        return {
            "snapshot": snapshot,
            "advanced": advanced,
            "max_tool_calls": max_tool_calls,
            "max_run_seconds": max_run_seconds,
            "thread_id": thread_id,
            "rendered": rendered,
            "missing": missing,
            "spec_by_name": spec_by_name,
            "collector": collector,
            "graph": graph,
            "config": config,
            "history_len": history_len,
            "payload": payload,
        }

    def _build_result(
        self,
        request: RuntimeRequest,
        ctx: dict[str, Any],
        messages: list,
        finish_reason: str,
        duration_ms: int,
        *,
        usage: dict[str, int] | None = None,
        streamed_message_id: str = "",
        error: "ApiException | None" = None,
    ) -> RuntimeResult:
        usage = dict(usage or {})
        if not usage.get("totalTokens"):
            usage = self._usage(ctx["snapshot"], ctx["rendered"], request.content, messages)
        new_messages = messages[ctx["history_len"]:]
        chat_messages = self._to_chat_messages(
            new_messages, ctx["collector"], request, ctx["advanced"], finish_reason, ctx["max_run_seconds"],
        )
        if streamed_message_id:
            for message in reversed(chat_messages):
                if message["role"] == "assistant":
                    message["id"] = streamed_message_id
                    break
        logs = self._build_logs(
            request, ctx["snapshot"], ctx["collector"], duration_ms, finish_reason,
            usage, ctx["missing"], ctx["max_tool_calls"], error=error,
        )
        return RuntimeResult(
            run_id=request.run_id,
            thread_id=ctx["thread_id"],
            messages=chat_messages,
            logs=logs,
            finish_reason=finish_reason,
            usage=usage,
            duration_ms=duration_ms,
            # 与 PRD 口径一致：纯上下文加载不计入，L3 脚本执行计入。
            tool_call_count=sum(
                1 for event in ctx["collector"].tool_events if event.get("kind") not in SKILL_CONTEXT_KINDS
            ),
            missing_variables=ctx["missing"],
        )

    async def _ainvoke(self, ctx: dict[str, Any]) -> dict[str, Any]:
        try:
            return await asyncio.wait_for(
                ctx["graph"].ainvoke(ctx["payload"], ctx["config"]),
                timeout=ctx["max_run_seconds"],
            )
        except (asyncio.TimeoutError, TimeoutError):
            values: dict[str, Any] = {}
            try:
                state = await ctx["graph"].aget_state(ctx["config"])
                values = state.values if state and state.values else {}
            except Exception:  # noqa: BLE001
                pass
            return {"messages": values.get("messages", []), "finish_reason": "timeout", "usage": values.get("usage") or {}}

    async def run(self, request: RuntimeRequest) -> RuntimeResult:
        started = time.perf_counter()
        ctx: dict[str, Any] | None = None
        try:
            ctx = await self._prepare_run(request, streaming=False)
            try:
                final = await self._ainvoke(ctx)
            except Exception as exc:  # noqa: BLE001
                # 尚未产生任何模型输出时，checkpointer 失效可安全降级重跑
                if ctx["collector"].model_spans or not await self._degrade_checkpointer(exc):
                    raise
                ctx = await self._prepare_run(request, streaming=False, retried=True)
                final = await self._ainvoke(ctx)
        except Exception as exc:  # noqa: BLE001
            duration_ms = int((time.perf_counter() - started) * 1000)
            raise self._failure(request, ctx, exc, duration_ms) from exc
        duration_ms = int((time.perf_counter() - started) * 1000)
        finish_reason = str(final.get("finish_reason") or "stop")
        return self._build_result(
            request, ctx, list(final.get("messages") or []), finish_reason, duration_ms,
            usage=dict(final.get("usage") or {}),
        )

    # 输入校验类错误不产生运行日志，避免无效请求刷屏。
    SKIP_FAILURE_LOG_CODES = {"missing_variable"}

    def _failure(
        self,
        request: RuntimeRequest,
        ctx: dict[str, Any] | None,
        exc: BaseException,
        duration_ms: int,
    ) -> ApiException:
        """把任意异常统一成 ApiException，并附带可供落库的失败日志。"""
        if isinstance(exc, ApiException):
            failure = exc
        else:
            failure = map_upstream_error(exc) or ApiException(
                "agent_run_failed", f"运行失败：{str(exc)[:200]}", 500
            )
        failure.duration_ms = duration_ms
        if failure.code in self.SKIP_FAILURE_LOG_CODES:
            failure.logs = []
            return failure
        if ctx is not None:
            failure.logs = self._build_logs(
                request, ctx["snapshot"], ctx["collector"], duration_ms, "failed",
                {}, ctx["missing"], ctx["max_tool_calls"], error=failure,
            )
        else:
            # 图尚未构建就失败（如上游凭据缺失），此时仍要留下一条会话级失败日志。
            failure.logs = [self._prepare_failure_log(request, failure, duration_ms)]
        return failure

    @staticmethod
    def _prepare_failure_log(request: RuntimeRequest, error: ApiException, duration_ms: int) -> dict[str, Any]:
        agent_name = str(request.snapshot.get("name") or "智能体")
        label = SOURCE_LABELS.get(request.source, "测试会话")
        summary = request.content if len(request.content) <= 60 else f"{request.content[:60]}…"
        return make_log_entry(
            f"{agent_name} / {label}",
            summary,
            log_type="session",
            source=request.source,
            status="failed",
            runId=request.run_id,
            threadId=request.thread_id,
            agentId=request.agent_id,
            durationMs=duration_ms,
            inputSummary=json.dumps({"message": request.content}, ensure_ascii=False),
            outputSummary=f"errorCode: {error.code}：{error.message[:120]}",
            errorCode=error.code,
            errorMessage=error.message,
        )

    async def run_stream(self, request: RuntimeRequest) -> AsyncIterator[dict[str, Any]]:
        """真流式运行：token / 工具事件实时产出，结束后附带完整 RuntimeResult。"""
        started = time.perf_counter()
        try:
            ctx = await self._prepare_run(request, streaming=True)
        except Exception as exc:  # noqa: BLE001
            duration_ms = int((time.perf_counter() - started) * 1000)
            error = self._failure(request, None, exc, duration_ms)
            yield {
                "type": "run_error",
                "code": error.code,
                "message": error.message,
                "result": None,
                "logs": error.logs,
                "durationMs": duration_ms,
            }
            return
        message_id = ""
        message_open = False
        produced = False
        yield {"type": "run_started", "runId": request.run_id, "threadId": ctx["thread_id"]}

        attempt = 0
        while True:
            graph = ctx["graph"]
            finish_reason = "stop"
            error: ApiException | None = None
            iterator = None
            deadline = asyncio.get_running_loop().time() + ctx["max_run_seconds"]
            try:
                iterator = graph.astream_events(ctx["payload"], ctx["config"], version="v2").__aiter__()
                while True:
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        raise asyncio.TimeoutError
                    try:
                        event = await asyncio.wait_for(iterator.__anext__(), timeout=remaining)
                    except StopAsyncIteration:
                        break
                    kind = event.get("event")
                    data = event.get("data") or {}
                    if kind == "on_chat_model_stream":
                        chunk = data.get("chunk")
                        reasoning = self._chunk_reasoning(chunk)
                        if reasoning:
                            produced = True
                            yield {"type": "thinking_delta", "delta": reasoning}
                        text = self._chunk_text(chunk)
                        if text:
                            produced = True
                            if not message_open:
                                message_id = new_id("msg-")
                                message_open = True
                                yield {"type": "message_start", "messageId": message_id}
                            yield {"type": "token", "messageId": message_id, "delta": text}
                    elif kind == "on_tool_start":
                        produced = True
                        if message_open:
                            yield {"type": "message_end", "messageId": message_id}
                            message_open = False
                        tool_name = str(event.get("name") or "")
                        spec = ctx["spec_by_name"].get(tool_name)
                        yield {
                            "type": "tool_start",
                            "toolCallId": str(event.get("run_id") or ""),
                            "name": spec.name if spec else tool_name,
                            "args": data.get("input") if isinstance(data.get("input"), dict) else {},
                        }
                    elif kind == "on_tool_end":
                        produced = True
                        output = data.get("output")
                        content = getattr(output, "content", output)
                        yield {
                            "type": "tool_result",
                            "toolCallId": str(event.get("run_id") or ""),
                            "status": "success",
                            "summary": self._summarize_result(content),
                        }
                    elif kind == "on_tool_error":
                        produced = True
                        yield {
                            "type": "tool_result",
                            "toolCallId": str(event.get("run_id") or ""),
                            "status": "failed",
                            "summary": str(data.get("error") or "工具执行失败")[:200],
                        }
            except (asyncio.TimeoutError, TimeoutError):
                finish_reason = "timeout"
                error = ApiException("agent_run_timeout", "运行超过最大时长限制，已终止", 504)
            except Exception as exc:  # noqa: BLE001
                # 尚未向客户端产出任何事件时，checkpointer 失效可降级重跑一次
                if not produced and attempt == 0 and await self._degrade_checkpointer(exc):
                    attempt = 1
                    ctx = await self._prepare_run(request, streaming=True, retried=True)
                    continue
                mapped = map_upstream_error(exc)
                error = mapped or ApiException("agent_run_failed", f"运行失败：{str(exc)[:200]}", 500)
                finish_reason = "failed"
            finally:
                if iterator is not None:
                    try:
                        await iterator.aclose()
                    except Exception:  # noqa: BLE001
                        pass
            break

        values: dict[str, Any] = {}
        try:
            state = await ctx["graph"].aget_state(ctx["config"])
            values = state.values if state and state.values else {}
        except Exception:  # noqa: BLE001
            pass
        messages = list(values.get("messages") or [])
        usage = dict(values.get("usage") or {})
        duration_ms = int((time.perf_counter() - started) * 1000)
        if message_open:
            yield {"type": "message_end", "messageId": message_id}
        if error is not None:
            result = self._build_result(
                request, ctx, messages, finish_reason, duration_ms,
                usage=usage, streamed_message_id=message_id, error=error,
            )
            yield {"type": "run_error", "code": error.code, "message": error.message, "result": result}
            return
        finish_reason = str(values.get("finish_reason") or "stop")
        result = self._build_result(
            request, ctx, messages, finish_reason, duration_ms,
            usage=usage, streamed_message_id=message_id,
        )
        yield {"type": "run_finished", "result": result}

    def _build_graph(
        self,
        model: Any,
        tools: list[BaseTool],
        spec_by_name: dict[str, ToolSpec],
        collector: _Collector,
        checkpointer: Any,
        *,
        mcp_servers: dict[str, dict] | None = None,
        auto_retry: bool,
        streaming: bool = False,
        run_id: str = "",
        thread_id: str = "",
        agent_id: str = "",
        skills: dict[str, dict] | None = None,
    ):
        tools_by_name = {tool.name: tool for tool in tools}
        skill_map = skills or {}
        max_retries = 2 if auto_retry else 0

        async def prepare(state: AgentState) -> dict:
            return {"tool_call_count": 0, "finish_reason": "stop", "started_at": time.time()}

        async def model_node(state: AgentState) -> dict:
            started = time.perf_counter()
            messages = [SystemMessage(content=state["system_prompt"])] + [
                normalize_tool_calls(message) for message in state["messages"]
            ]
            if streaming:
                reply = await self._stream_model(model, messages, max_retries)
            else:
                reply = await invoke_with_retry(model, messages, max_retries=max_retries)
            collector.model_spans.append({
                "duration_ms": int((time.perf_counter() - started) * 1000),
                "content": str(reply.content),
                "tool_calls": len(getattr(reply, "tool_calls", []) or []),
            })
            usage = dict(state.get("usage") or {"inputTokens": 0, "outputTokens": 0, "totalTokens": 0})
            meta = getattr(reply, "usage_metadata", None) or {}
            usage["inputTokens"] = int(usage.get("inputTokens", 0)) + int(meta.get("input_tokens", 0) or 0)
            usage["outputTokens"] = int(usage.get("outputTokens", 0)) + int(meta.get("output_tokens", 0) or 0)
            usage["totalTokens"] = int(usage.get("totalTokens", 0)) + int(meta.get("total_tokens", 0) or 0)
            return {"messages": [reply], "usage": usage}

        async def tools_node(state: AgentState) -> dict:
            last = state["messages"][-1]
            calls = list(getattr(last, "tool_calls", []) or [])
            invalid_calls = list(getattr(last, "invalid_tool_calls", []) or [])
            remaining = max(0, state["max_tool_calls"] - state["tool_call_count"])
            results: list[ToolMessage] = []
            loaded = list(state.get("loaded_skills") or [])
            business_calls = 0
            skipped = 0
            for index, call in enumerate(calls):
                tool_name = str(call.get("name") or "")
                tool = tools_by_name.get(tool_name)
                spec = spec_by_name.get(tool_name)
                is_skill = spec is not None and spec.kind in SKILL_KINDS
                is_context_load = spec is not None and spec.kind in SKILL_CONTEXT_KINDS
                # 纯上下文加载不占预算；脚本执行与业务工具同等计数。
                if not is_context_load and business_calls >= remaining:
                    skipped += 1
                    continue
                if not is_context_load:
                    business_calls += 1
                started = time.perf_counter()
                status = "success"
                mcp_duration: int | None = None
                marker = ""
                if is_skill and spec is not None and spec.kind == "skill":
                    marker = f"{spec.resource_id}@{skill_map.get(spec.resource_id, {}).get('version', '')}"
                if marker and marker in loaded:
                    # L2 会话内去重：正文已在此前的 messages 中，不再重复灌入上下文。
                    output = json.dumps({
                        "status": "loaded",
                        "level": 2,
                        "cached": True,
                        "summary": "该 Skill 指令已在本会话加载过，请直接遵循此前收到的指令，无需重复加载。",
                    }, ensure_ascii=False)
                elif tool is None:
                    output = json.dumps({"status": "error", "message": "工具未注册"}, ensure_ascii=False)
                    status = "failed"
                elif spec is not None and spec.kind == "mcp":
                    server = dict((mcp_servers or {}).get(spec.resource_id) or {"id": spec.resource_id})
                    outcome = await invoke_mcp_tool(server, tool, call.get("args") or {})
                    status = str(outcome["status"])
                    mcp_duration = int(outcome["durationMs"])
                    output = (
                        str(outcome["output"])
                        if status == "success"
                        else json.dumps({"status": "error", "message": outcome["error"]}, ensure_ascii=False)
                    )
                else:
                    # 兜底超时，避免任何工具无限挂起整个 run。
                    fallback_timeout = max(30.0, float(limit("chatTimeoutMs", 150000)) / 1000)
                    try:
                        output = await asyncio.wait_for(tool.ainvoke(call.get("args") or {}), timeout=fallback_timeout)
                    except Exception as exc:  # noqa: BLE001
                        output = json.dumps({"status": "error", "message": str(exc)[:200]}, ensure_ascii=False)
                        status = "failed"
                duration_ms = mcp_duration if mcp_duration is not None else int((time.perf_counter() - started) * 1000)
                summary = self._summarize_result(output)
                await record_in_new_session(
                    kind=spec.kind if spec else "tool",
                    resource_id=spec.resource_id if spec else "",
                    tool_key=spec.key.split(":", 2)[-1] if spec else tool_name,
                    status=status,
                    duration_ms=duration_ms,
                    run_id=run_id,
                )
                if marker and marker not in loaded:
                    loaded.append(marker)
                if is_skill and spec is not None:
                    args = call.get("args") or {}
                    target_id = str(args.get("skillId") or spec.resource_id)[:64]
                    await record_skill_load(
                        run_id=run_id,
                        thread_id=thread_id,
                        agent_id=agent_id,
                        skill_id=target_id,
                        version=str(skill_map.get(target_id, {}).get("version", ""))[:32],
                        level=2 if spec.kind == "skill" else 3,
                        action=spec.kind,
                        member=str(args.get("path") or "")[:255],
                        status=status,
                        chars=len(str(output)),
                    )
                collector.tool_events.append({
                    "timestamp": now_iso(),
                    "kind": spec.kind if spec else "tool",
                    "name": spec.name if spec else tool_name,
                    "resource_id": spec.resource_id if spec else "",
                    "args": call.get("args") or {},
                    "status": status,
                    "duration_ms": duration_ms,
                    "summary": summary,
                    "output": str(output)[:500],
                })
                results.append(ToolMessage(
                    content=str(output),
                    tool_call_id=_tool_call_id(call, index),
                    name=tool_name,
                ))
            for index, invalid in enumerate(invalid_calls):
                # 非法工具调用无法执行，明确反馈给模型以便自纠，id 与回传时的归一化保持一致。
                results.append(ToolMessage(
                    content=json.dumps(
                        {"status": "error", "message": "工具调用参数不是合法 JSON，未执行"},
                        ensure_ascii=False,
                    ),
                    tool_call_id=_tool_call_id(invalid, index, invalid=True),
                    name=str(invalid.get("name") or "unknown"),
                ))
            return {
                "messages": results,
                "tool_call_count": state["tool_call_count"] + business_calls,
                "finish_reason": "tool_limit" if skipped else state["finish_reason"],
                "loaded_skills": loaded,
            }

        async def finalize(state: AgentState) -> dict:
            last = state["messages"][-1] if state["messages"] else None
            finish = state["finish_reason"]
            if isinstance(last, AIMessage) and getattr(last, "tool_calls", None) and not str(last.content).strip():
                finish = "tool_limit"
                return {
                    "messages": [AIMessage(content=f"已达到最大工具调用次数（{state['max_tool_calls']} 次），本次运行在此终止。")],
                    "finish_reason": finish,
                }
            return {"finish_reason": finish}

        def route(state: AgentState) -> str:
            last = state["messages"][-1] if state["messages"] else None
            if not getattr(last, "tool_calls", None):
                return "finalize"
            if state["tool_call_count"] >= state["max_tool_calls"]:
                return "finalize"
            return "tools"

        builder = StateGraph(AgentState)
        builder.add_node("prepare", prepare)
        builder.add_node("model", model_node)
        builder.add_node("tools", tools_node)
        builder.add_node("finalize", finalize)
        builder.add_edge(START, "prepare")
        builder.add_edge("prepare", "model")
        builder.add_conditional_edges("model", route, {"tools": "tools", "finalize": "finalize"})
        builder.add_edge("tools", "model")
        builder.add_edge("finalize", END)
        return builder.compile(checkpointer=checkpointer)

    @staticmethod
    async def _stream_model(model: Any, messages: list, max_retries: int) -> Any:
        chunks: list[Any] = []
        attempt = 0
        while True:
            try:
                async for chunk in model.astream(messages):
                    chunks.append(chunk)
                break
            except Exception as exc:  # noqa: BLE001
                if chunks or attempt >= max_retries or not is_retryable(exc):
                    raise
                attempt += 1
                await asyncio.sleep(0.6 * (2 ** attempt))
        if not chunks:
            return AIMessage(content="")
        reply = chunks[0]
        for chunk in chunks[1:]:
            reply = reply + chunk
        return reply

    @staticmethod
    def _chunk_reasoning(chunk: Any) -> str:
        """提取推理模型的思考增量，兼容 additional_kwargs 与结构化 content 块。"""
        if chunk is None:
            return ""
        extra = getattr(chunk, "additional_kwargs", None) or {}
        value = extra.get("reasoning_content") or extra.get("reasoning") or extra.get("thinking")
        if isinstance(value, str):
            return value
        content = getattr(chunk, "content", None)
        if isinstance(content, list):
            return "".join(
                str(block.get("text") or block.get("content") or "")
                for block in content
                if isinstance(block, dict) and block.get("type") in ("reasoning", "thinking", "reasoning_content")
            )
        return ""

    @staticmethod
    def _chunk_text(chunk: Any) -> str:
        if chunk is None:
            return ""
        content = getattr(chunk, "content", None)
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if isinstance(block, str):
                    parts.append(block)
                elif isinstance(block, dict) and block.get("type") in ("text", "text_delta"):
                    parts.append(str(block.get("text") or block.get("content") or ""))
            return "".join(parts)
        return ""

    @staticmethod
    def _summarize_result(output: Any) -> str:
        try:
            parsed = json.loads(str(output))
            if isinstance(parsed, dict):
                return str(parsed.get("summary") or parsed.get("status") or "工具执行完成")
        except (json.JSONDecodeError, TypeError):
            pass
        return str(output)[:200]

    @staticmethod
    def _usage(snapshot: dict, rendered: str, content: str, messages: list) -> dict[str, int]:
        # 上游未返回 usage_metadata 时不按字符数臆造 token 数，如实返回 0。
        return {"inputTokens": 0, "outputTokens": 0, "totalTokens": 0}

    def _to_chat_messages(
        self,
        messages: list,
        collector: _Collector,
        request: RuntimeRequest,
        advanced: dict,
        finish_reason: str,
        max_run_seconds: float,
    ) -> list[dict[str, Any]]:
        output: list[dict[str, Any]] = []

        def push(role: str, content: str, *, timestamp: str | None = None, **extra: Any) -> None:
            output.append({
                "id": new_id("msg-"),
                "role": role,
                "content": content,
                "timestamp": timestamp or now_iso(),
                **extra,
            })

        push("user", request.content)
        for event in collector.tool_events:
            push(
                "tool",
                "",
                timestamp=event["timestamp"],
                toolCall={
                    "name": event["name"],
                    "args": json.dumps(event["args"], ensure_ascii=False),
                    "status": event["status"],
                    "result": event["summary"],
                },
            )
        if advanced.get("outputThinkingSummary"):
            tool_count = len(collector.tool_events)
            push("assistant", f"思考摘要：已完成 {tool_count} 次工具调用，正在汇总结果并组织回答（不输出模型私有推理链）。")

        for message in messages:
            if isinstance(message, AIMessage) and not getattr(message, "tool_calls", None) and str(message.content).strip():
                push("assistant", str(message.content))

        if finish_reason == "timeout":
            push("assistant", f"本次运行超过 {max_run_seconds:.0f} 秒上限，已终止。已产生的工具调用与日志已保留，可在调用日志中按 runId 查看。")
        if len(output) <= 1:
            push("assistant", "模型未返回有效内容，请检查提示词与模型配置后重试。")
        return output

    def _build_logs(
        self,
        request: RuntimeRequest,
        snapshot: dict,
        collector: _Collector,
        duration_ms: int,
        finish_reason: str,
        usage: dict[str, int],
        missing: list[str],
        max_tool_calls: int,
        error: "ApiException | None" = None,
    ) -> list[dict[str, Any]]:
        logs: list[dict[str, Any]] = []
        index = 0

        for event in collector.tool_events:
            entry = make_log_entry(
                event["name"],
                f"工具调用{'成功' if event['status'] == 'success' else '失败'}（第 {index + 1} 次，上限 {max_tool_calls} 次）",
                log_type=event["kind"],
                source=request.source,
                resource_id=event["resource_id"],
                runId=request.run_id,
                threadId=request.thread_id,
                agentId=request.agent_id,
                durationMs=event["duration_ms"],
                inputSummary=json.dumps(event["args"], ensure_ascii=False),
                outputSummary=event["output"],
            )
            logs.append(entry)
            index += 1

        model = snapshot.get("model") or {}
        params = snapshot.get("modelParams") or {}
        model_log = make_log_entry(
            f"{model.get('name') or '模型'} / 推理",
            f"LangGraph model 节点完成，温度 {params.get('temperature', 0.7)}，工具调用意图 {sum(span['tool_calls'] for span in collector.model_spans)} 次",
            log_type="model",
            source=request.source,
            resource_id=str(model.get("id") or ""),
            runId=request.run_id,
            threadId=request.thread_id,
            agentId=request.agent_id,
            durationMs=sum(span["duration_ms"] for span in collector.model_spans),
            tokenUsage=usage,
            inputSummary=json.dumps({"messages": "[已脱敏]", "stream": False}, ensure_ascii=False),
            outputSummary="已生成最终回复",
        )
        logs.append(model_log)
        index += 1

        status = "success" if finish_reason in ("stop", "tool_limit") else "failed"
        notes = [f"finishReason: {finish_reason}", f"工具调用 {len(collector.tool_events)} 次（上限 {max_tool_calls} 次）"]
        if missing:
            notes.append(f"缺失变量以空值兜底：{', '.join(missing)}")
        if finish_reason == "timeout":
            notes.append("运行超过 maxRunSeconds，已取消图执行")
        if error is not None:
            notes.append(f"errorCode: {error.code}：{error.message[:120]}")
        agent_name = str(snapshot.get("name") or "智能体")
        label = SOURCE_LABELS.get(request.source, "测试会话")
        session_log = make_log_entry(
            f"{agent_name} / {label}",
            request.content if len(request.content) <= 60 else f"{request.content[:60]}…",
            log_type="session",
            source=request.source,
            status=status,
            runId=request.run_id,
            threadId=request.thread_id,
            agentId=request.agent_id,
            durationMs=duration_ms,
            tokenUsage=usage,
            inputSummary=json.dumps({"message": request.content}, ensure_ascii=False),
            outputSummary="；".join(notes),
            errorCode=error.code if error is not None else None,
            errorMessage=error.message if error is not None else None,
        )
        logs.append(session_log)
        return logs


_engine: RuntimeEngine | None = None


def get_runtime_engine() -> RuntimeEngine:
    global _engine
    if _engine is None:
        _engine = RuntimeEngine()
    return _engine
