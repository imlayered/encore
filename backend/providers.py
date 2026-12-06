"""Saved model connections and streaming protocol adapters."""
import copy
import json
import time
from contextlib import asynccontextmanager
from urllib.parse import quote, urlsplit
import httpx
from . import db, provider_keys

_context_cache = {}


KEEP_LOADED_SECONDS = 30 * 86400   # idle TTL before LM Studio unloads the model


def public(row):
    return {key: value for key, value in row.items() if key not in ("key_cipher", "user_id", "model")} | {"has_key": bool(row["key_cipher"]), "keep_loaded": bool(row.get("keep_loaded"))}


def get(connection_id, user_id, model=None, *, need_model=True):
    """Load a connection with `model` filled in."""
    if connection_id is None:
        return None
    row = db.one("SELECT * FROM model_connections WHERE id=? AND user_id=?", connection_id, user_id)
    if not row:
        raise ValueError("Model connection not found. Select another model.")
    # Only legacy connections store a model.
    model = (model.strip() if isinstance(model, str) else "") or row["model"]
    if not model and need_model:
        raise ValueError(f"Choose a model for {row['name']}.")
    return row | {"api_key": provider_keys.decrypt(row["key_cipher"]), "model": model}


def describe_error(exc, connection):
    """A message for a failed request to the model server that says which server it was and what to check."""
    if connection:
        who = f"the model server for {connection['name']} ({urlsplit(connection['base_url']).netloc})"
        fix = "Check that it's running and reachable from the encore server, or pick another model."
    else:
        who, fix = "encore's built-in model server", "An admin may need to load the model in Settings."
    if isinstance(exc, httpx.ConnectError):
        return f"Couldn't connect to {who}. {fix}"
    if isinstance(exc, httpx.TimeoutException):
        return f"{who[0].upper() + who[1:]} took too long to respond. {fix}"
    if isinstance(exc, (httpx.RemoteProtocolError, httpx.ReadError)):
        return f"The connection to {who} was cut off mid-reply. {fix}"
    return f"The request to {who} failed: {exc or type(exc).__name__}"


def normalize_url(url):
    url = url.strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("Enter an HTTP(S) API base URL without credentials, query or fragment")
    for suffix in ("/chat/completions", "/messages", "/models"):
        if url.endswith(suffix):url = url[:-len(suffix)]
    if not urlsplit(url).path:url += "/v1"
    return url


def background_model(connection_id, user_id):
    """Most recently used model on a connection, for background jobs (avoids model swaps on LM Studio/Ollama)."""
    row = db.one("SELECT model_label FROM chats WHERE connection_id=? AND user_id=? AND model_label IS NOT NULL ORDER BY updated DESC LIMIT 1", connection_id, user_id)
    return row["model_label"] if row else None


def system_model_set(user_id):
    row = db.one("SELECT data FROM user_settings WHERE user_id=?", user_id)
    data = row["data"] if row else {}
    return data.get("system_connection_id") is not None and bool(data.get("system_model")) and bool(
        db.one("SELECT 1 FROM model_connections WHERE id=? AND user_id=?", data["system_connection_id"], user_id))


def system_connection(user_id, fallback_connection_id):
    """Connection and model for background jobs: the user's System model setting, else the fallback connection."""
    row = db.one("SELECT data FROM user_settings WHERE user_id=?", user_id)
    data = row["data"] if row else {}
    cid, model = data.get("system_connection_id"), data.get("system_model")
    if cid is not None and model:
        try:
            return get(cid, user_id, model)
        except ValueError:
            pass  # chosen connection was removed
    if fallback_connection_id is None:
        return None
    return get(fallback_connection_id, user_id, background_model(fallback_connection_id, user_id))


async def loaded_context(client, connection):
    """Loaded context length (LM Studio, llama.cpp), or None when unknown or not loaded yet."""
    if connection["kind"] == "anthropic":
        return None
    key = (connection["base_url"], connection["model"])
    cached = _context_cache.get(key)
    if cached and time.monotonic() - cached[0] < 15:
        return cached[1]
    root = connection["base_url"].removesuffix("/v1")
    value = None
    try:
        response = await client.get(f"{root}/api/v0/models/{quote(connection['model'], safe='/')}", headers=headers(connection), timeout=5)
        if response.status_code == 200:
            value = response.json().get("loaded_context_length")
        if value is None and connection["kind"] == "llama":
            response = await client.get(root + "/props", headers=headers(connection), timeout=5)
            if response.status_code == 200:
                value = response.json().get("default_generation_settings", {}).get("n_ctx")
    except (httpx.HTTPError, ValueError, AttributeError):
        value = None
    value = value if isinstance(value, int) and value > 0 else None
    _context_cache[key] = (time.monotonic(), value)
    return value


async def model_loaded(client, connection):
    """Whether the model is in memory (LM Studio, Ollama), or None when the server can't say."""
    if connection["kind"] == "anthropic" or not connection.get("model"):
        return None
    root = connection["base_url"].removesuffix("/v1")
    try:
        response = await client.get(f"{root}/api/v0/models/{quote(connection['model'], safe='/')}", headers=headers(connection), timeout=3)
        if response.status_code == 200 and isinstance(state := response.json().get("state"), str):
            return state == "loaded"
        if connection["kind"] == "llama":
            response = await client.get(root + "/api/ps", headers=headers(connection), timeout=3)
            if response.status_code == 200:
                running = response.json().get("models") or []
                return any(connection["model"] in (m.get("name"), m.get("model")) for m in running)
    except (httpx.HTTPError, ValueError, AttributeError):
        pass
    return None


def headers(connection):
    if connection["kind"] == "anthropic":
        return {"x-api-key": connection.get("api_key", ""), "anthropic-version": "2023-06-01"}
    return {"Authorization": "Bearer " + connection["api_key"]} if connection.get("api_key") else {}


@asynccontextmanager
async def model_lease(connection, *, scheduled=False):
    if connection is not None:
        yield
    else:
        from .model_manager import manager
        async with manager.lease(scheduled=scheduled):yield


def _content(value):
    if isinstance(value, str):return [{"type":"text", "text":value}] if value else []
    result=[]
    for part in value or []:
        if part.get("type") == "text":
            if part.get("text"):result.append({"type":"text", "text":part["text"]})
        elif part.get("type") == "image_url":
            url=part["image_url"]["url"]
            if url.startswith("data:"):
                media,data=url.split(",",1)
                result.append({"type":"image", "source":{"type":"base64", "media_type":media[5:].split(";")[0], "data":data}})
            else:result.append({"type":"image", "source":{"type":"url", "url":url}})
    return result


def anthropic_body(connection, history, tools, level):
    system=[];messages=[]
    for item in history:
        role=item["role"]
        if role=="system":system.append(item["content"]);continue
        if role=="tool":
            role="user";content=[{"type":"tool_result","tool_use_id":item["tool_call_id"],"content":item["content"]}]
        elif item.get("_anthropic_content"):
            content=copy.deepcopy(item["_anthropic_content"])
        else:
            content=_content(item.get("content"))
            for tool in item.get("tool_calls",[]):
                content.append({"type":"tool_use","id":tool["id"],"name":tool["function"]["name"],"input":json.loads(tool["function"].get("arguments") or "{}")})
        if not content:continue
        if messages and messages[-1]["role"]==role:messages[-1]["content"].extend(content)
        else:messages.append({"role":role,"content":content})
    body={"model":connection["model"],"system":"\n\n".join(system),"messages":messages,"max_tokens":connection["max_tokens"],"stream":True}
    if tools:body["tools"]=[{"name":tool["function"]["name"],"description":tool["function"].get("description", ""),"input_schema":tool["function"]["parameters"]} for tool in tools]
    mode=connection["reasoning_mode"]
    if level == "off" and mode.startswith("anthropic_"):body["thinking"]={"type":"disabled"}
    if level != "off" and mode=="anthropic_adaptive":
        body["thinking"]={"type":"adaptive"};body["output_config"]={"effort":{"low":"low","high":"high","xhigh":"max"}[level]}
    elif level != "off" and mode=="anthropic_budget":
        budget={"low":1024,"high":4096,"xhigh":8192}[level]
        if connection["max_tokens"]<=budget:raise ValueError("Increase max output tokens above the selected thinking budget")
        body["thinking"]={"type":"enabled","budget_tokens":budget}
    return body


async def completions(client, connection, body):
    native=connection["kind"]=="anthropic"
    level=body.get("chat_template_kwargs",{}).get("reasoning_effort","off")
    if native:
        outgoing=anthropic_body(connection,body["messages"],body.get("tools",[]),level)
        endpoint="/messages"
    else:
        outgoing={"model":connection["model"],"messages":[{k:v for k,v in m.items() if not k.startswith("_")} for m in body["messages"]],"stream":True,"stream_options":{"include_usage":True}}
        outgoing["max_tokens" if connection["kind"]=="llama" else "max_completion_tokens"]=connection["max_tokens"]
        mode=connection["reasoning_mode"]
        if mode=="llama":outgoing["chat_template_kwargs"]=body["chat_template_kwargs"]
        elif mode=="openai":outgoing["reasoning_effort"]={"off":"none","low":"low","high":"high","xhigh":"high"}[level]
        if connection["kind"]=="llama" and mode!="openai":outgoing["temperature"]=body["temperature"]
        if body.get("tools"):outgoing["tools"]=body["tools"]
        if connection.get("keep_loaded"):
            # LM Studio ttl / Ollama keep_alive.
            outgoing["ttl" if connection["kind"]=="openai" else "keep_alive"]=KEEP_LOADED_SECONDS if connection["kind"]=="openai" else -1
        endpoint="/chat/completions"
    async with client.stream("POST",connection["base_url"]+endpoint,json=outgoing,headers=headers(connection)) as response:
        if response.status_code!=200:
            detail = "Check the connection, model and API key."
            try:
                error = json.loads(await response.aread()).get("error", {})
                if isinstance(error,dict) and isinstance(error.get("message"),str):detail = error["message"]
            except (ValueError,TypeError):pass
            if connection.get("api_key"):detail = detail.replace(connection["api_key"],"[redacted]")
            raise RuntimeError(f"API request failed (HTTP {response.status_code}): {detail[:300]}")
        blocks={};arguments={};counts={};finished=False
        async for line in response.aiter_lines():
            if not line.startswith("data:"):continue
            raw=line[5:].strip()
            if not raw or raw=="[DONE]":continue
            event=json.loads(raw)
            if not native:
                if event.get("error"):
                    error=event["error"];detail=error.get("message") if isinstance(error,dict) else error
                    detail=str(detail or "unknown error")
                    if connection.get("api_key"):detail=detail.replace(connection["api_key"],"[redacted]")
                    raise RuntimeError(f"The API returned an error while generating a reply: {detail[:300]}")
                yield event;continue
            kind=event.get("type");delta={};finish=None
            if kind=="error":raise RuntimeError("The Anthropic-compatible API returned a streaming error")
            if kind=="message_start":counts.update(event.get("message",{}).get("usage",{}))
            elif kind=="content_block_start":
                index=event["index"];block=copy.deepcopy(event["content_block"]);blocks[index]=block
                if block["type"]=="tool_use":
                    arguments[index]=""
                    delta={"tool_calls":[{"index":index,"id":block["id"],"function":{"name":block["name"],"arguments":json.dumps(block["input"]) if block.get("input") else ""}}]}
                elif block["type"]=="text":delta={"content":block.get("text", "")}
                elif block["type"]=="thinking":delta={"reasoning_content":block.get("thinking", "")}
            elif kind=="content_block_delta":
                index=event["index"];part=event["delta"];block=blocks[index]
                if part["type"]=="text_delta":block["text"]=block.get("text","")+part["text"];delta={"content":part["text"]}
                elif part["type"]=="thinking_delta":block["thinking"]=block.get("thinking","")+part["thinking"];delta={"reasoning_content":part["thinking"]}
                elif part["type"]=="signature_delta":block["signature"]=block.get("signature","")+part["signature"]
                elif part["type"]=="input_json_delta":
                    arguments[index]+=part["partial_json"];delta={"tool_calls":[{"index":index,"function":{"arguments":part["partial_json"]}}]}
            elif kind=="content_block_stop":
                index=event["index"]
                if arguments.get(index):blocks[index]["input"]=json.loads(arguments[index])
            elif kind=="message_delta":
                counts.update(event.get("usage",{}));reason=event.get("delta",{}).get("stop_reason")
                finish="tool_calls" if reason=="tool_use" else "length" if reason=="max_tokens" else "stop"
            elif kind=="message_stop":
                finished=True
                yield {"choices":[],"usage":{"prompt_tokens":sum(counts.get(k,0) for k in ("input_tokens","cache_creation_input_tokens","cache_read_input_tokens")),"completion_tokens":counts.get("output_tokens",0)},"_native_content":[blocks[i] for i in sorted(blocks)]}
            if delta or finish:yield {"choices":[{"delta":delta,"finish_reason":finish}]}
        if native and not finished:raise RuntimeError("The API connection ended before the reply finished")


async def stream(client, connection, body, local_url):
    if connection is not None:
        async for event in completions(client,connection,body):yield event
        return
    async with client.stream("POST",local_url+"/v1/chat/completions",json=body) as response:
        if response.status_code!=200:raise RuntimeError(f"Model server error {response.status_code}")
        async for line in response.aiter_lines():
            if not line.startswith("data:"):continue
            raw=line[5:].strip()
            if raw and raw!="[DONE]":yield json.loads(raw)
