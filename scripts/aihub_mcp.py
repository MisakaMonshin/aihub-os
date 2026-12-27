#!/usr/bin/env python3
"""Zero-dependency Python 3.12 stdio MCP server (JSON-RPC 2.0) for AIHub-OSS."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from typing import Any, Dict, List, Optional


if __package__:
    from . import academy, agent_hub, ledger, multimodal, router, squad
else:
    import academy
    import agent_hub
    import ledger
    import multimodal
    import router
    import squad


SERVER_INFO = {"name": "aihub-oss", "version": "2.5.1"}
DEFAULT_PROTOCOL_VERSION = "2024-11-05"

CREW_PRESETS: Dict[str, List[str]] = {
    "auto": ["xai:grok-3-mini", "openai:gpt-4.1-mini", "opencode:opencode/deepseek-v4.1-flash-free"],
    "free": ["opencode:opencode/deepseek-v4.1-flash-free", "opencode:opencode/hy4-flash-free", "ollama:llama3.2"],
    "flash": ["xai:grok-3-mini", "openai:gpt-4.1-nano", "opencode:opencode/deepseek-v4.1-flash-free"],
    "flagship": ["xai:grok-3", "openai:gpt-4.1", "deepseek:deepseek-reasoner"],
}

_PLATFORMS = ["xai", "openai", "deepseek", "openrouter", "ollama", "opencode", "stepfun", "custom"]

TOOLS_SCHEMA: List[Dict[str, Any]] = [
    {
        "name": "aihub_ask",
        "description": "Dispatch a task via semantic tier routing (free/flash/pro/flagship) or explicit platform/model.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "prompt": {"type": "string", "description": "Task instruction or prompt text."},
                "tier": {"type": "string", "enum": ["free", "flash", "pro", "flagship", "0x", "fast", "main", "hard"]},
                "platform": {"type": "string", "enum": _PLATFORMS},
                "model": {"type": "string"},
                "role": {"type": "string"},
                "files": {"type": "array", "items": {"type": "string"}},
                "images": {"type": "array", "items": {"type": "string"}},
                "output_format": {"type": "string", "enum": ["markdown", "json", "bullets"]},
                "timeout": {"type": "integer", "default": 120, "minimum": 1, "maximum": 3600},
                "tag": {"type": "string"},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "aihub_crew",
        "description": "Run parallel multi-model workers across providers using a preset or explicit platform[:model] specs.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "prompt": {"type": "string"},
                "preset": {"type": "string", "enum": ["free", "flash", "auto", "flagship"], "default": "free"},
                "specs": {"type": "array", "items": {"type": "string"}},
                "role": {"type": "string"},
                "files": {"type": "array", "items": {"type": "string"}},
                "output_format": {"type": "string", "enum": ["markdown", "json", "bullets"]},
                "timeout": {"type": "integer", "default": 180, "minimum": 1, "maximum": 3600},
                "max_concurrency": {"type": "integer", "default": 4, "minimum": 1, "maximum": 8},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "aihub_status",
        "description": "Inspect provider readiness, circuit-breaker cooldowns, and expiry alerts.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "offline": {"type": "boolean", "default": True},
                "include_matrix": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "aihub_ledger",
        "description": "Inspect trailing call telemetry ledger statistics, route cooldowns, or reset circuit breakers.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "days": {"type": "integer", "default": 7, "minimum": 1, "maximum": 365},
                "reset_health": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "academy_ask",
        "description": "Query a specialized engineering persona (architect, auditor, reliability, security, synthesizer).",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "fellow": {"type": "string", "enum": list(academy.FELLOWS.keys())},
                "prompt": {"type": "string"},
                "tier": {"type": "string", "enum": ["free", "flash", "pro", "flagship"]},
                "files": {"type": "array", "items": {"type": "string"}},
                "images": {"type": "array", "items": {"type": "string"}},
                "archive": {"type": "boolean", "default": False},
                "timeout": {"type": "integer", "default": 120, "minimum": 1, "maximum": 3600},
            },
            "required": ["fellow", "prompt"],
        },
    },
    {
        "name": "academy_seminar",
        "description": "Convene a multi-persona roundtable seminar with optional Round 2 cross-review synthesis.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "topic": {"type": "string"},
                "preset": {"type": "string", "enum": ["audit", "architecture", "crisis_triage"]},
                "fellows": {"type": "array", "items": {"type": "string"}},
                "rounds": {"type": "integer", "default": 2, "minimum": 1, "maximum": 2},
                "tier_override": {"type": "string", "enum": ["free", "flash", "pro", "flagship"], "default": "pro"},
                "files": {"type": "array", "items": {"type": "string"}},
                "archive": {"type": "boolean", "default": True},
                "timeout": {"type": "integer", "default": 120, "minimum": 1, "maximum": 3600},
            },
            "required": ["topic"],
        },
    },
    {
        "name": "academy_list_lore",
        "description": "List architecture & protocol markdown docs under academy/lore.",
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
    },
    {
        "name": "academy_get_lore_doc",
        "description": "Read a specific architecture markdown document by ID or filename.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "name": {"type": "string"},
                "max_chars": {"type": "integer", "default": 20000, "minimum": 500, "maximum": 100000},
            },
            "required": ["name"],
        },
    },
    {
        "name": "academy_search_lore",
        "description": "Search architecture docs under academy/lore for keywords.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "default": 5, "minimum": 1, "maximum": 50},
            },
            "required": ["query"],
        },
    },
    {
        "name": "aihub_vision",
        "description": "Analyze 1-4 local images or data:image base64 URLs (SSRF-safe, <=15MB).",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "prompt": {"type": "string"},
                "images": {"type": "array", "items": {"type": "string"}},
                "tier": {"type": "string", "enum": ["free", "flash", "pro", "flagship"], "default": "pro"},
                "platform": {"type": "string", "enum": ["xai", "openai", "gemini"]},
                "model": {"type": "string"},
                "timeout": {"type": "integer", "default": 120, "minimum": 1, "maximum": 3600},
                "tag": {"type": "string"},
            },
            "required": ["prompt", "images"],
        },
    },
    {
        "name": "aihub_generate_image",
        "description": "Generate images via configured OpenAI-compatible image providers and save atomically to disk.",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "prompt": {"type": "string"},
                "images": {"type": "array", "items": {"type": "string"}},
                "size": {"type": "string", "default": "1024x1024"},
                "n": {"type": "integer", "default": 1, "minimum": 1, "maximum": 4},
                "output_dir": {"type": "string"},
                "filename": {"type": "string"},
                "platform": {"type": "string", "enum": ["xai", "openai"]},
                "model": {"type": "string"},
                "timeout": {"type": "integer", "default": 120, "minimum": 1, "maximum": 3600},
                "tag": {"type": "string"},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "aihub_squad",
        "description": "Run bounded parallel workers on one provider, then run a Team Lead verifier (`goldfish` = zero-history blind review).",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "prompt": {"type": "string"},
                "platform": {"type": "string", "enum": _PLATFORMS, "default": "xai"},
                "preset": {"type": "string", "enum": ["code_review", "feature_design", "docs_and_qa", "deep_audit", "goldfish"], "default": "code_review"},
                "roles": {"type": "array", "items": {"type": "string"}},
                "jobs": {"type": "array", "items": {"type": "object"}},
                "worker_model": {"type": "string"},
                "lead_platform": {"type": "string", "enum": _PLATFORMS},
                "lead_model": {"type": "string"},
                "files": {"type": "array", "items": {"type": "string"}},
                "max_concurrency": {"type": "integer", "minimum": 1, "maximum": 16},
                "timeout": {"type": "integer", "default": 180, "minimum": 1, "maximum": 3600},
                "archive": {"type": "boolean", "default": False},
                "tag": {"type": "string"},
                "include_worker_texts": {"type": "boolean", "default": False},
            },
        },
    },
]


class InvalidParamsError(Exception):
    pass


def _validate_schema(value, schema, path="arguments"):
    types = {"string": str, "integer": int, "boolean": bool, "array": list, "object": dict}
    kind = schema.get("type")
    if kind in types and type(value) is not types[kind]:
        raise InvalidParamsError(f"{path} must be {kind}")
    if "enum" in schema and value not in schema["enum"]:
        raise InvalidParamsError(f"{path} has invalid value")
    if kind == "integer":
        if value < schema.get("minimum", value) or value > schema.get("maximum", value):
            raise InvalidParamsError(f"{path} out of bounds")
    if kind == "object":
        props = schema.get("properties", {})
        if any(k not in value for k in schema.get("required", [])):
            raise InvalidParamsError(f"{path} missing required field")
        if schema.get("additionalProperties") is False and value.keys() - props.keys():
            raise InvalidParamsError(f"{path} contains unknown fields")
        for key, item in value.items():
            if key in props:
                _validate_schema(item, props[key], f"{path}.{key}")
    if kind == "array" and "items" in schema:
        for item in value:
            _validate_schema(item, schema["items"], path + "[]")


def _int_arg(args: Dict[str, Any], key: str, default: int, *, min_val: int = 1, max_val: Optional[int] = None) -> int:
    raw = args.get(key)
    if raw is None:
        return default
    if isinstance(raw, bool) or (isinstance(raw, float) and not raw.is_integer()):
        raise InvalidParamsError(f"'{key}' must be an integer.")
    val = int(raw)
    if val < min_val or (max_val is not None and val > max_val):
        raise InvalidParamsError(f"'{key}' out of bounds: {val}")
    return val


def _tool_text(payload: Any, is_error: bool = False) -> Dict[str, Any]:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2)
    return {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}


def _handle_aihub_ask(args: Dict[str, Any]) -> Dict[str, Any]:
    prompt = args.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise InvalidParamsError("'prompt' must be a non-empty string.")
    timeout = _int_arg(args, "timeout", 120, min_val=1, max_val=3600)
    files = args.get("files")
    images = args.get("images")
    if images:
        res = multimodal.vision_query(prompt=prompt, images=images, tier=str(args.get("tier") or "pro"), platform=args.get("platform"), model=args.get("model"), timeout=timeout, caller="mcp", tag=args.get("tag"))
        return _tool_text(res, is_error=not res.get("ok", True))
    if args.get("platform"):
        res = router.direct_query(platform=str(args["platform"]), model=args.get("model"), prompt=prompt, role=args.get("role"), context_files=files, output_format=args.get("output_format"), timeout=timeout, caller="mcp", tag=args.get("tag"))
    else:
        res = router.route_query(prompt=prompt, tier=str(args.get("tier") or "free"), role=args.get("role"), context_files=files, output_format=args.get("output_format"), timeout=timeout, caller="mcp", tag=args.get("tag"))
    return _tool_text(res, is_error=False)


def _handle_aihub_crew(args: Dict[str, Any]) -> Dict[str, Any]:
    prompt = args.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise InvalidParamsError("'prompt' must be a non-empty string.")
    specs = args.get("specs") or CREW_PRESETS[str(args.get("preset") or "free")]
    jobs = []
    for sp in specs:
        plat, _, mod = str(sp).partition(":")
        jobs.append({"platform": plat, "model": mod or None, "task": prompt, "role": args.get("role"), "context_files": args.get("files"), "output_format": args.get("output_format")})
    rep = agent_hub.AgentHub().dispatch_multi_crew(jobs=jobs, max_concurrency=_int_arg(args, "max_concurrency", 4, min_val=1, max_val=8), timeout=_int_arg(args, "timeout", 180, min_val=1, max_val=3600))
    return _tool_text(rep, is_error=False)


def _handle_aihub_status(args: Dict[str, Any]) -> Dict[str, Any]:
    st = agent_hub.AgentHub().status(offline=bool(args.get("offline", True)))
    if not args.get("include_matrix", False):
        st.pop("_model_matrix", None)
    st["_health"] = ledger.get_health()
    st["_expiry_alerts"] = router.expiry_alerts()
    st["multimodal"] = multimodal.multimodal_status()
    return _tool_text(st, is_error=False)


def _handle_aihub_ledger(args: Dict[str, Any]) -> Dict[str, Any]:
    days = _int_arg(args, "days", 7, min_val=1, max_val=365)
    out: Dict[str, Any] = {"summary": ledger.summarize(days=days), "health": ledger.get_health()}
    if args.get("reset_health"):
        out["reset_health"] = ledger.reset_health()
    return _tool_text(out, is_error=False)


def _handle_academy_ask(args: Dict[str, Any]) -> Dict[str, Any]:
    return _tool_text(academy.ask_fellow(str(args.get("fellow") or ""), str(args.get("prompt") or ""), tier=args.get("tier") or "pro", images=args.get("images"), context_files=args.get("files"), archive=bool(args.get("archive", False)), timeout=_int_arg(args, "timeout", 120), caller="mcp"))


def _handle_academy_seminar(args: Dict[str, Any]) -> Dict[str, Any]:
    return _tool_text(academy.run_seminar(str(args.get("topic") or ""), preset=args.get("preset") or "audit", fellows=args.get("fellows"), rounds=_int_arg(args, "rounds", 2, min_val=1, max_val=2), tier_override=args.get("tier_override") or "pro", context_files=args.get("files"), archive=bool(args.get("archive", True)), timeout=_int_arg(args, "timeout", 120), caller="mcp"))


def _handle_academy_list_lore(args: Dict[str, Any]) -> Dict[str, Any]:
    return _tool_text({"docs": academy.list_lore_docs()})


def _handle_academy_get_lore_doc(args: Dict[str, Any]) -> Dict[str, Any]:
    return _tool_text(academy.get_lore_doc(str(args.get("name") or ""), max_chars=_int_arg(args, "max_chars", 20000, min_val=500, max_val=100000)))


def _handle_academy_search_lore(args: Dict[str, Any]) -> Dict[str, Any]:
    return _tool_text({"hits": academy.search_lore(str(args.get("query") or ""), limit=_int_arg(args, "limit", 5, min_val=1, max_val=50))})


def _handle_aihub_vision(args: Dict[str, Any]) -> Dict[str, Any]:
    return _tool_text(multimodal.vision_query(prompt=str(args.get("prompt") or ""), images=args.get("images") or [], tier=str(args.get("tier") or "pro"), platform=args.get("platform"), model=args.get("model"), timeout=_int_arg(args, "timeout", 120), caller="mcp", tag=args.get("tag")))


def _handle_aihub_generate_image(args: Dict[str, Any]) -> Dict[str, Any]:
    return _tool_text(multimodal.generate_image(prompt=str(args.get("prompt") or ""), images=args.get("images"), size=str(args.get("size") or "1024x1024"), n=_int_arg(args, "n", 1, min_val=1, max_val=4), output_dir=args.get("output_dir"), filename=args.get("filename"), platform=args.get("platform"), model=args.get("model"), timeout=_int_arg(args, "timeout", 120), caller="mcp", tag=args.get("tag")))


def _handle_aihub_squad(args: Dict[str, Any]) -> Dict[str, Any]:
    rep = squad.run_squad(
        prompt=str(args.get("prompt") or ""),
        platform=str(args.get("platform") or "xai"),
        worker_model=args.get("worker_model"),
        lead_platform=args.get("lead_platform"),
        lead_model=args.get("lead_model"),
        preset=args.get("preset"),
        roles=args.get("roles"),
        jobs=args.get("jobs"),
        context_files=args.get("files"),
        max_concurrency=args.get("max_concurrency"),
        timeout=_int_arg(args, "timeout", 180, min_val=1, max_val=3600),
        archive=bool(args.get("archive", False)),
        caller="mcp",
        tag=args.get("tag"),
    )
    if not bool(args.get("include_worker_texts", False)):
        rep = {**rep, "workers": [{**{k: v for k, v in w.items() if k != "text"}, "text_chars": len(w.get("text") or "")} for w in rep.get("workers") or []]}
    return _tool_text(rep, is_error=not bool(rep.get("ok")))


_TOOL_HANDLERS = {
    "aihub_ask": _handle_aihub_ask,
    "aihub_crew": _handle_aihub_crew,
    "aihub_status": _handle_aihub_status,
    "aihub_ledger": _handle_aihub_ledger,
    "academy_ask": _handle_academy_ask,
    "academy_seminar": _handle_academy_seminar,
    "academy_list_lore": _handle_academy_list_lore,
    "academy_get_lore_doc": _handle_academy_get_lore_doc,
    "academy_search_lore": _handle_academy_search_lore,
    "aihub_vision": _handle_aihub_vision,
    "aihub_generate_image": _handle_aihub_generate_image,
    "aihub_squad": _handle_aihub_squad,
}


def handle_rpc_message(msg: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    if "id" not in msg:
        return None
    req_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if not isinstance(params, dict):
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "params must be an object"}}
    if method == "initialize":
        pv = params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION
        return {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": pv, "capabilities": {"tools": {}}, "serverInfo": SERVER_INFO}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS_SCHEMA}}
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments", {})
        if name not in _TOOL_HANDLERS or not isinstance(arguments, dict):
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": f"Invalid tool call: {name!r}"}}
        try:
            schema = next(t["inputSchema"] for t in TOOLS_SCHEMA if t["name"] == name)
            _validate_schema(arguments, schema)
            with contextlib.redirect_stdout(sys.stderr):
                return {"jsonrpc": "2.0", "id": req_id, "result": _TOOL_HANDLERS[name](arguments)}
        except InvalidParamsError as exc:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": str(exc)}}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": req_id, "result": _tool_text(f"Error: {exc}", is_error=True)}
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main() -> int:
    if __package__:
        from .env_loader import load_env
    else:
        from env_loader import load_env
    load_env()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=SERVER_INFO["version"])
    parser.parse_args()
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    while True:
        raw_line = sys.stdin.buffer.readline()
        if not raw_line:
            break
        text = raw_line.decode("utf-8", errors="replace").strip()
        if not text:
            continue
        try:
            msg = json.loads(text)
        except json.JSONDecodeError:
            sys.stdout.buffer.write((json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}) + "\n").encode("utf-8"))
            sys.stdout.buffer.flush()
            continue
        resp = handle_rpc_message(msg)
        if resp is not None:
            sys.stdout.buffer.write((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
            sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
