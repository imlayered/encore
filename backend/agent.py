"""Agent loop for chats and background tasks: streams the model, runs tool calls, reports progress."""
import asyncio
import json
import re
import time
from datetime import datetime

import httpx

from . import memory, webtools, usage, reminders, providers
from .mcp_manager import manager as mcp

LLAMA = "http://127.0.0.1:8081"
CTX_CHAR_BUDGET = 80_000   # older tool results are trimmed past this

WEB_TOOLS = [
    {"type": "function", "function": {
        "name": "web_search",
        "description": "Search the web. Returns results with title, url and snippet. Set news=true for recent news/events.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "The search query"},
            "news": {"type": "boolean", "description": "Search recent news articles instead of general web pages"}},
            "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "open_url",
        "description": "Open a web page and return its readable text. Use after web_search to read the most relevant results.",
        "parameters": {"type": "object", "properties": {"url": {"type": "string", "description": "Full http(s) URL"}},
                       "required": ["url"]}}},
]

MEMORY_TOOLS = [
    {"type": "function", "function": {
        "name": "save_memory",
        "description": "Save a lasting fact about the user to long-term memory (one short third-person sentence).",
        "parameters": {"type": "object", "properties": {"fact": {"type": "string", "description": "e.g. 'Lives in Ashburn, Virginia'"}},
                       "required": ["fact"]}}},
    {"type": "function", "function": {
        "name": "delete_memory",
        "description": "Delete a saved memory by its id (the number in [brackets] in your memory list).",
        "parameters": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}}},
]
REMINDER_TOOLS = [
    {"type": "function", "function": {
        "name": "create_reminder", "description": "Schedule an actual notification via ntfy. Use for explicit reminder requests. Provide delay_seconds for relative delays, or at for an absolute ISO 8601 timestamp WITH timezone offset. Never claim success unless this tool succeeds.",
        "parameters": {"type": "object", "properties": {
            "message": {"type": "string", "description": "The reminder text to notify the user with"},
            "delay_seconds": {"type": "number", "description": "Seconds from now, e.g. 1200 for 20 minutes"},
            "at": {"type": "string", "description": "Absolute ISO time including timezone, e.g. 2026-12-06T09:00:00-05:00"}}, "required": ["message"]}}},
    {"type": "function", "function": {"name": "list_reminders", "description": "List the user's reminders and delivery status.", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "cancel_reminder", "description": "Cancel one of the user's pending reminders by id.", "parameters": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}}},
]

MEMORY_TOOL_NAMES = {"save_memory", "delete_memory"}

TOOL_CALL_TEXT = re.compile(r"<tool_call>.*?(</tool_call>|$)", re.S)
# GLM vision models wrap answers in these markers.
BOX_MARKERS = re.compile(r"<\|(?:begin|end)_of_box\|>")


def with_clock(messages: list) -> list:
    """The messages to send, with the current time on the newest user message.

    The time lives there rather than in the system prompt because the server reuses the processed
    start of a conversation only while it stays byte-identical: a clock at the top changes every
    minute and forces it to re-read the whole conversation (minutes, on a long chat)."""
    out = list(messages)
    for i in range(len(out) - 1, -1, -1):
        m = out[i]
        if m.get("role") != "user":
            continue
        stamp = f"[Sent {datetime.now().astimezone().strftime('%a %Y-%m-%d %H:%M %Z')}]\n"
        content = m.get("content")
        if isinstance(content, str):
            out[i] = {**m, "content": stamp + content}
        elif isinstance(content, list):
            out[i] = {**m, "content": [{"type": "text", "text": stamp}] + content}
        break
    return out


def system_prompt(settings: dict, *, web: bool, mcp_on: bool, task_mode: bool, budget: int,
                  memories: list | None = None, incognito: bool = False, model_name: str | None = None) -> str:
    """memories=None means memory is turned off for this user."""
    now = datetime.now().astimezone()
    s = (f"You are encore, a helpful, friendly and knowledgeable assistant running locally "
         f"as encore. Your current model is {json.dumps(model_name or 'Qwen4-35B-A3B (local)')}. "
         f"Today is {now.strftime('%A, %B %d, %Y')} ({now.tzname()}, UTC{now.strftime('%z')}); the time of the latest message is noted on it. "
         "Answer clearly. Use Markdown (headings, lists, tables, code blocks) when it improves readability. "
         "Speak directly to the user: never narrate your own reasoning, plans or tool use in the reply "
         "(no \"The user wants…\" or \"I should call…\") — just give the answer.")
    if incognito:
        s += "\nThis is an incognito conversation. Chat history is not saved. Memory changes, reminders, and connected apps are unavailable; do not claim to save anything. Saved personalization, if provided, is read-only."
    if not task_mode and not incognito:
        s += ("\nYou can create, list and cancel real reminders via create_reminder, list_reminders and cancel_reminder. "
              "For explicit reminder requests, call the tool; only confirm a reminder after it succeeds. "
              "Use delay_seconds for relative times, and include the correct timezone offset for absolute times. "
              "Reminder delivery uses ntfy without loading the model. If setup is missing, explain how to enable it.")
    if web:
        s += ("\n\nYou have web access via web_search and open_url. Use them for current events, prices, weather, "
              "recent releases, or specific facts you're unsure of — not for things you already know well "
              "(general explanations, math, coding). Be efficient: usually one or two searches and reading the two "
              "or three best results is enough. When you use information from a page, cite it inline as a numbered "
              "markdown link like [1](https://example.com/page). Never invent URLs.")
    if mcp_on:
        s += "\n\nYou also have tools from connected apps (MCP servers); use them when the request needs them."
    if web or mcp_on:
        s += f"\nYou can make at most {budget} tool calls for this reply."
    if task_mode:
        s += ("\n\nYou are running as an autonomous background task: the user is not watching and cannot answer "
              "questions. Don't ask for clarification — make reasonable assumptions and state them. Work through the job efficiently — stop researching as soon as you have enough to do it well — "
              "then finish with a complete, well-structured final result (a report, summary, or the "
              "requested output). Start the final result directly; don't narrate what you did step by step.")
    if settings.get("display_name"):
        s += "\nThe user’s preferred display name is " + json.dumps(settings["display_name"]) + "."
    if memories is not None:
        s += memory.prompt_block(memories)
    if settings.get("custom", "").strip():
        s += "\n\nThe user's custom instructions:\n" + settings["custom"].strip()
    return s


CHARS_PER_TOKEN = 3.6   # deliberately low so estimates err large
TOOL_CHARS_PER_TOKEN = 2.8
CONTEXT_MARGIN = 512    # chat template + first reply tokens
# Context-overflow error wording across model servers.
CONTEXT_OVERFLOW = re.compile(r"greater than the context length|exceeds? (?:the )?(?:available )?context|context[_ ]length[_ ]exceeded"
                              r"|maximum context length|context window|too many tokens|prompt is too long", re.I)


def _duration(seconds):
    """Total reply time for the stats line: 4.2s, 38s, 2m 05s."""
    if seconds < 10:
        return f"{seconds:.1f}s"
    if seconds < 60:
        return f"{seconds:.0f}s"
    return f"{int(seconds // 60)}m {int(seconds % 60):02d}s"


def _drop_tools(tools, mcp_map):
    """Next smaller tool set after a context overflow (MCP first, then all), or None."""
    without_apps = [t for t in tools if t["function"]["name"] not in mcp_map]
    if len(without_apps) < len(tools):
        return without_apps, "Apps were"
    return ([], "Tools were") if tools else (None, None)


async def _note(msg, emit, text, shown_notices):
    if text in shown_notices:
        return
    msg["steps"] = [s for s in msg["steps"] if s.get("type") != "notice"]
    msg["steps"].append({"type": "notice", "text": text})
    await emit("steps", msg)


def estimate_tokens(history: list, tools: list | None) -> int:
    """Rough prompt size in tokens; images count as a flat amount."""
    chars = len(json.dumps(tools or [])) * CHARS_PER_TOKEN / TOOL_CHARS_PER_TOKEN
    images = 0
    for m in history:
        content = m.get("content")
        if isinstance(content, list):
            for part in content:
                if part.get("type") == "image_url":images += 1
                else:chars += len(part.get("text") or "")
        else:
            chars += len(content or "")
        chars += len(json.dumps(m.get("tool_calls") or []))
    return int(chars / CHARS_PER_TOKEN) + images * 1000


async def _fit_context(client, connection, history, body, tools, mcp_map, msg, emit, shown_notices=frozenset()):
    """Drop tools until the request fits the loaded context; raise if it still can't. Returns the tools to use."""
    limit = await providers.loaded_context(client, connection)
    if not limit:
        return tools
    room = limit - CONTEXT_MARGIN
    for label, keep in (("Apps were", lambda t: t["function"]["name"] not in mcp_map), ("Tools were", lambda t: False)):
        if estimate_tokens(history, body.get("tools")) <= room or not body.get("tools"):
            break
        smaller = [t for t in tools if keep(t)]
        if len(smaller) == len(tools):
            continue
        tools = smaller
        if tools:body["tools"] = tools
        else:body.pop("tools", None)
        await _note(msg, emit, f"{label} left out to fit {connection['model']}'s {limit:,}-token context. Raise its context length on the model server to use them.", shown_notices)
    need = estimate_tokens(history, body.get("tools"))
    if need > room:
        raise RuntimeError(f"{connection['model']} is loaded with a {limit:,}-token context, but this conversation needs about {need:,} tokens. "
                           "Raise the model's context length on the model server (in LM Studio: My Models → model settings → Context Length), reload it, and try again.")
    return tools


def _trim_context(history: list):
    """Stub out the oldest tool outputs when the conversation outgrows the context."""
    total = sum(len(m.get("content") or "") for m in history)
    for m in history:
        if total <= CTX_CHAR_BUDGET:
            break
        if m["role"] == "tool" and len(m["content"]) > 200:
            total -= len(m["content"]) - 60
            m["content"] = "[older tool output removed to save space]"


async def _run_tool(name: str, args: dict, mcp_map: dict, step: dict, user_id: int | None = None) -> str:
    if name in {"create_reminder", "list_reminders", "cancel_reminder"}:
        step.update(type="reminder", action=name)
        if user_id is None:
            step["error"] = "Sign in to use reminders"
            return "Error: " + step["error"]
        try:
            if name == "create_reminder":
                result = reminders.create(user_id, args.get("message"), delay_seconds=args.get("delay_seconds"), at=args.get("at"))
                step.update(message=result["message"], due=result["due"])
                return json.dumps({"id": result["id"], "message": result["message"], "due": datetime.fromtimestamp(result["due"]).astimezone().isoformat(), "status": "pending", "delivery": "ntfy; keep the encore web server running"})
            if name == "list_reminders":
                return json.dumps(reminders.list_for(user_id))
            cancelled = reminders.cancel(user_id, int(args["id"]))
            if not cancelled:
                raise ValueError("Reminder is already sent, sending, cancelled, or not found")
            return "Reminder cancelled."
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            step["error"] = str(exc)
            return "Error: " + str(exc)
    if name in MEMORY_TOOL_NAMES and user_id is None:
        step.update(type="memory", error="Memory is unavailable in this conversation")
        return "Error: memory is unavailable in this conversation"
    if name == "save_memory":
        fact = str(args.get("fact") or args.get("content") or "").strip()
        step.update(type="memory", action="saved", content=fact)
        try:
            mid = memory.add(user_id, fact)
            step["id"] = mid
            return f"Saved to memory as [{mid}]."
        except ValueError as e:
            step["error"] = str(e)
            return f"Error: {e}"
    if name == "delete_memory":
        step.update(type="memory", action="deleted")
        try:
            removed = memory.delete(user_id, int(args.get("id")))
        except (TypeError, ValueError):
            removed = None
        if removed is None:
            step["error"] = "no such memory"
            return "Error: no memory with that id."
        step["content"] = removed
        return f"Deleted memory: {removed}"
    if name == "web_search":
        step.update(type="search", query=args.get("query", ""))
        try:
            res = await asyncio.to_thread(webtools.web_search, step["query"], 6, bool(args.get("news")))
            step["results"] = res
            return json.dumps([{"n": i + 1, **r} for i, r in enumerate(res)])
        except Exception as e:
            step["error"] = str(e)
            return f"Error: {e}"
    if name == "open_url":
        step.update(type="open", url=args.get("url", ""))
        try:
            d = await asyncio.to_thread(webtools.fetch_page, step["url"])
            step.update(title=d["title"], url=d["url"])
            return f"URL: {d['url']}\nTitle: {d['title']}\n\n{d['text']}" + ("\n\n[page truncated]" if d["truncated"] else "")
        except Exception as e:
            step["error"] = str(e)
            return f"Error: {e}"
    if name in mcp_map:
        conn, tool = mcp_map[name]
        step.update(type="mcp", server=conn.cfg["name"], tool=tool, args=args)
        out = await mcp.call(conn, tool, args)
        step["preview"] = out[:400]
        if out.startswith("Error:"):
            step["error"] = out[6:].strip()[:300]
        return out
    step.update(type="mcp", server="?", tool=name, error="unknown tool")
    return f"Error: unknown tool {name}"


def thinking_options(think=False, reasoning_level=None):
    level = reasoning_level if reasoning_level is not None else ("high" if think else "off")
    if level not in {"off", "low", "high", "xhigh"}:
        raise ValueError("Unsupported reasoning level")
    return {"enable_thinking": level != "off", "reasoning_effort": level}


async def run_agent(history: list, *, settings: dict, web: bool, think: bool, use_mcp: bool,
                    budget: int, on_event=None, user_id: int | None = None, use_memory: bool = False, usage_kind: str = "chat", reasoning_level: str | None = None, connection: dict | None = None, shown_notices=frozenset()) -> dict:
    """Run until the model gives a final answer and return that message. `history` starts with the system message.

    on_event(kind, msg) is awaited on progress: "content", "reasoning", "steps", "content_set".
    """
    msg = {"role": "assistant", "content": "", "reasoning": "", "steps": []}
    emit = on_event or (lambda *a: asyncio.sleep(0))
    tools, mcp_map = [], {}
    if web:
        tools += WEB_TOOLS
    if use_mcp:
        specs, mcp_map = mcp.tool_specs()
        tools += specs
    if user_id is not None and usage_kind == "chat":
        tools += REMINDER_TOOLS
    if use_memory and user_id is not None:
        tools += MEMORY_TOOLS
    allowed_tool_names = {tool["function"]["name"] for tool in tools}
    calls_used, tokens, gen_s, think_start = 0, 0, 0.0, None
    started = time.perf_counter()

    async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=10)) as client:
        # On-demand servers (LM Studio) load the model on first request; show that until output arrives.
        loading = on_event is not None and connection is not None and await providers.model_loaded(client, connection) is False
        if loading:
            await emit("loading", connection["model"])
        while True:
            offer_tools = tools and calls_used < budget
            _trim_context(history)
            body = {"messages": with_clock(history), "stream": True, "temperature": settings.get("temp", 0.7),
                    "stream_options": {"include_usage": True}, "top_p": 0.8, "top_k": 20, "chat_template_kwargs": thinking_options(think, reasoning_level)}
            if usage_kind == "incognito":
                body["cache_prompt"] = False
            if offer_tools:
                body["tools"] = tools
            if connection is not None:
                tools = await _fit_context(client, connection, history, body, tools, mcp_map, msg, emit, shown_notices)
                allowed_tool_names = {tool["function"]["name"] for tool in tools}
            round_text, calls, finish = "", {}, None
            t0 = time.perf_counter()
            native_content = None
            streamed = False
            try:
                async for payload in providers.stream(client, connection, body, LLAMA):
                    streamed = True
                    if loading:
                        loading = False
                        await emit("loaded", None)
                    if "_native_content" in payload:native_content = payload["_native_content"]
                    if payload.get("usage"):
                        usage.record(user_id, usage_kind, payload["usage"], connection["model"] if connection else None)
                    ch = (payload.get("choices") or [None])[0]
                    if not ch:
                        continue
                    d = ch.get("delta") or {}
                    finish = ch.get("finish_reason") or finish
                    if d.get("reasoning_content"):
                        think_start = think_start or time.perf_counter()
                        msg["reasoning"] += d["reasoning_content"]
                        tokens += 1
                        await emit("reasoning", d["reasoning_content"])
                    if d.get("content"):
                        d["content"] = BOX_MARKERS.sub("", d["content"])
                    if d.get("content"):
                        if think_start and "thinkSecs" not in msg:
                            msg["thinkSecs"] = max(1, round(time.perf_counter() - think_start))
                        round_text += d["content"]
                        msg["content"] += d["content"]
                        tokens += 1
                        await emit("content", d["content"])
                    for tc in d.get("tool_calls") or []:
                        c = calls.setdefault(tc.get("index", 0), {"id": "", "type": "function",
                                                                   "function": {"name": "", "arguments": ""}})
                        c["id"] = tc.get("id") or c["id"]
                        fn = tc.get("function") or {}
                        c["function"]["name"] += fn.get("name") or ""
                        c["function"]["arguments"] += fn.get("arguments") or ""
                        tokens += 1
            except RuntimeError as exc:
                # Prompt too long for the loaded context: retry with fewer tools.
                overflow = not streamed and CONTEXT_OVERFLOW.search(str(exc))
                smaller, label = _drop_tools(tools, mcp_map) if overflow else (None, None)
                if smaller is None and overflow:
                    model = connection["model"] if connection else "The model"
                    raise RuntimeError(f"This conversation is too long for {model}'s context, even without tools. Raise the model's context length "
                                       "on the model server (in LM Studio: My Models → model settings → Context Length), reload it, or start a new chat.") from exc
                if smaller is None:
                    raise
                tools = smaller
                allowed_tool_names = {tool["function"]["name"] for tool in tools}
                model = connection["model"] if connection else "the model"
                await _note(msg, emit, f"{label} left out because the prompt was too long for {model}'s context. Raise its context length on the model server to use them.", shown_notices)
                continue
            gen_s += time.perf_counter() - t0

            if not calls or finish == "length":
                break

            # Tool calls: hide any preamble text, run them, loop.
            if round_text:
                msg["content"] = msg["content"][: len(msg["content"]) - len(round_text)]
                await emit("content_set", msg["content"])
            call_list = [calls[k] for k in sorted(calls)]
            history.append({"role": "assistant", "content": round_text, "tool_calls": call_list, **({"_anthropic_content": native_content} if native_content else {})})
            for call in call_list:
                is_memory = call["function"]["name"] in MEMORY_TOOL_NAMES and call["function"]["name"] in allowed_tool_names
                if calls_used >= budget and not is_memory:
                    history.append({"role": "tool", "tool_call_id": call["id"],
                                    "content": "Skipped: tool budget used up."})
                    continue
                if not is_memory:          # memory tools don't count against the budget
                    calls_used += 1
                try:
                    args = json.loads(call["function"]["arguments"] or "{}")
                except ValueError:
                    args = {}
                step = {"pending": True}
                msg["steps"].append(step)
                await emit("steps", msg)
                if call["function"]["name"] not in allowed_tool_names:
                    step.update(type="mcp", server="encore", tool=call["function"]["name"], error="Tool unavailable in this conversation")
                    result = "Error: tool unavailable in this conversation"
                else:
                    result = await _run_tool(call["function"]["name"], args, mcp_map, step, user_id)
                step.pop("pending", None)
                await emit("steps", msg)
                history.append({"role": "tool", "tool_call_id": call["id"], "content": result})
            if calls_used >= budget:
                history[-1]["content"] += ("\n\n[You have used all your tool calls. Do not call any more tools — "
                                           "write your final answer now using what you found.]")

    msg["content"] = BOX_MARKERS.sub("", TOOL_CALL_TEXT.sub("", msg["content"])).strip()
    if tokens and gen_s:
        msg["stats"] = f"{tokens / gen_s:.1f} tok/s · {_duration(time.perf_counter() - started)}"
    return msg
