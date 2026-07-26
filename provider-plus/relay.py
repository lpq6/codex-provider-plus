#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterable


CODEX_HOME = Path(os.environ.get("CODEX_PROVIDER_PLUS_CODEX_HOME") or (Path.home() / ".codex")).expanduser()
APP_DIR = Path(os.environ.get("CODEX_PROVIDER_PLUS_APP_DIR") or (CODEX_HOME / "provider-plus")).expanduser()
LOG_DIR = APP_DIR / "logs"
STATE_PATH = APP_DIR / "profiles.json"
CONFIG_PATH = CODEX_HOME / "config.toml"
AUTH_PATH = CODEX_HOME / "auth.json"
MODELS_CACHE_PATH = CODEX_HOME / "models_cache.json"
CUSTOM_MODELS_PATH = CODEX_HOME / "custom-models.json"
LEGACY_PROVIDER_ROOT = CODEX_HOME / "provider-profiles"
LOCAL_API_KEY = "sk-codex-provider-plus-local"
MODEL_CACHE_REFRESH_SECONDS = 240.0
MODEL_CACHE_LOCK = threading.Lock()
MODEL_CACHE_LAST_WRITE_MONOTONIC = 0.0
READ_ONLY_TEST_MODE = any(flag in sys.argv for flag in ("--self-test", "--live-inject-test"))
DEFAULT_MODEL_WHITELIST = [
    "claude-sonnet-4-6",
    "claude-opus-4-7",
    "claude-haiku-4-5-20251001",
    "deepseek-chat",
    "deepseek-reasoner",
    "gemini-2.5-pro",
    "gemini-2.5-flash",
    "mimo-v2.5-pro",
    "kimi-k2",
    "kimi-k2.7-code",
    "qwen3-coder-plus",
    "glm-4.5",
]

APP_DIR.mkdir(parents=True, exist_ok=True)
LOG_DIR.mkdir(parents=True, exist_ok=True)


def now_iso() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def log(message: str) -> None:
    line = f"[{now_iso()}] {message}\n"
    try:
        with (LOG_DIR / "provider-plus.log").open("a", encoding="utf-8") as fh:
            fh.write(line)
    except Exception:
        pass
    print(line, end="", flush=True)


def json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def load_json(path: Path, default: Any) -> Any:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        log(f"failed to read json {path}: {exc}")
    return default


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{uuid.uuid4().hex}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def atomic_write_json(path: Path, obj: Any) -> None:
    atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def mask_secret(value: str | None) -> str:
    if not value:
        return "[empty]"
    if len(value) <= 12:
        return "[set]"
    return f"{value[:6]}...{value[-4:]}"


def normalize_base_url(base_url: str) -> str:
    return (base_url or "").strip().rstrip("/")


def join_url(base_url: str, suffix: str) -> str:
    base = normalize_base_url(base_url)
    suffix = suffix if suffix.startswith("/") else "/" + suffix
    return base + suffix


def safe_profile_id(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", (name or "").strip()).strip(".-")
    return slug or f"profile-{uuid.uuid4().hex[:8]}"


def toml_get_string(text: str, key: str) -> str:
    m = re.search(rf'(?m)^\s*{re.escape(key)}\s*=\s*"([^"]*)"', text)
    if m:
        return m.group(1)
    m = re.search(rf"(?m)^\s*{re.escape(key)}\s*=\s*'([^']*)'", text)
    return m.group(1) if m else ""


def toml_escape(value: str) -> str:
    return (value or "").replace("\\", "\\\\").replace('"', '\\"').replace("\r", "\\r").replace("\n", "\\n")


def parse_provider_toml(path: Path) -> dict[str, str]:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    return {
        "base_url": toml_get_string(text, "base_url"),
        "api_key": toml_get_string(text, "api_key"),
        "wire_api": toml_get_string(text, "wire_api") or "responses",
        "env_key": toml_get_string(text, "env_key"),
    }


def read_current_config() -> dict[str, str]:
    text = CONFIG_PATH.read_text(encoding="utf-8-sig", errors="replace") if CONFIG_PATH.exists() else ""
    provider_block = extract_section(text, "model_providers.custom")
    profile_block = extract_section(text, "profiles.custom")
    return {
        "model_provider": toml_get_string(text, "model_provider") or "custom",
        "model": toml_get_string(profile_block, "model") or toml_get_string(text, "model") or "",
        "base_url": toml_get_string(provider_block, "base_url"),
        "api_key": toml_get_string(provider_block, "api_key"),
        "wire_api": toml_get_string(provider_block, "wire_api") or "responses",
    }


def extract_section(text: str, section: str) -> str:
    pattern = rf"(?ms)^\[{re.escape(section)}\]\s*\r?\n.*?(?=^\[[^\r\n]+\]\s*$|\Z)"
    m = re.search(pattern, text)
    return m.group(0) if m else ""


def set_root_string(text: str, key: str, value: str) -> str:
    line = f'{key} = "{toml_escape(value)}"'
    first_section = re.search(r"(?m)^\[[^\r\n]+\]\s*$", text)
    head_end = first_section.start() if first_section else len(text)
    head = text[:head_end]
    tail = text[head_end:]
    pattern = rf'(?m)^[ \t]*{re.escape(key)}[ \t]*=[ \t]*(?:"[^"]*"|\'[^\']*\')[ \t]*$'
    if re.search(pattern, head):
        head = re.sub(pattern, line, head, count=1)
    else:
        if head and not head.endswith(("\n", "\r")):
            head += "\n"
        head += line + "\n"
    return head + tail


def set_section_string(text: str, section: str, key: str, value: str) -> str:
    header = f"[{section}]"
    line = f'{key} = "{toml_escape(value)}"'
    sec_re = re.compile(rf"(?ms)^\[{re.escape(section)}\]\s*\r?\n.*?(?=^\[[^\r\n]+\]\s*$|\Z)")
    m = sec_re.search(text)
    if not m:
        if text and not text.endswith(("\n", "\r")):
            text += "\n"
        return text + f"\n{header}\n{line}\n"
    block = m.group(0)
    pattern = rf'(?m)^[ \t]*{re.escape(key)}[ \t]*=[ \t]*(?:"[^"]*"|\'[^\']*\')[ \t]*$'
    if re.search(pattern, block):
        block = re.sub(pattern, line, block, count=1)
    else:
        if not block.endswith(("\n", "\r")):
            block += "\n"
        block += line + "\n"
    return text[: m.start()] + block + text[m.end() :]


def set_section_bool(text: str, section: str, key: str, value: bool) -> str:
    header = f"[{section}]"
    line = f"{key} = {'true' if value else 'false'}"
    sec_re = re.compile(rf"(?ms)^\[{re.escape(section)}\]\s*\r?\n.*?(?=^\[[^\r\n]+\]\s*$|\Z)")
    m = sec_re.search(text)
    if not m:
        if text and not text.endswith(("\n", "\r")):
            text += "\n"
        return text + f"\n{header}\n{line}\n"
    block = m.group(0)
    pattern = rf"(?m)^[ \t]*{re.escape(key)}[ \t]*=[ \t]*(?:true|false)[ \t]*$"
    if re.search(pattern, block):
        block = re.sub(pattern, line, block, count=1)
    else:
        if not block.endswith(("\n", "\r")):
            block += "\n"
        block += line + "\n"
    return text[: m.start()] + block + text[m.end() :]


def backup_file(path: Path, tag: str) -> str:
    if not path.exists():
        return ""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup_dir = CODEX_HOME / "backups" / "provider-plus"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f"{path.name}.{stamp}.{tag}.bak"
    shutil.copy2(path, backup)
    return str(backup)


class StateStore:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()
        self.data = self._load_or_init()

    def _load_or_init(self) -> dict[str, Any]:
        data = load_json(
            self.path,
            {
                "version": 1,
                "active_profile": "",
                "admin_port": 17856,
                "relay_port": 17857,
                "profiles": [],
            },
        )
        if "profiles" not in data or not isinstance(data["profiles"], list):
            data["profiles"] = []
        changed = self.import_legacy_profiles(data)
        if self.align_active_to_current_config(data):
            changed = True
        if (changed or not self.path.exists()) and not READ_ONLY_TEST_MODE:
            atomic_write_json(self.path, data)
        return data

    def save(self) -> None:
        with self.lock:
            atomic_write_json(self.path, self.data)

    def profiles(self) -> list[dict[str, Any]]:
        with self.lock:
            return list(self.data.get("profiles") or [])

    def active(self) -> dict[str, Any] | None:
        active_id = self.data.get("active_profile") or ""
        for profile in self.data.get("profiles") or []:
            if profile.get("id") == active_id or profile.get("name") == active_id:
                return profile
        return None

    def resolve_model(self, model: str) -> dict[str, Any] | None:
        """Resolve a native picker model to the matching provider profile."""
        requested = (model or "").strip()
        active = self.active()
        if not requested or (active and active.get("model") == requested):
            return active
        # GPT model ids are shared by many saved slots. The explicitly active
        # ConfigBox slot must win instead of selecting an arbitrary duplicate.
        if requested.lower().startswith("gpt-"):
            return active
        matches = [
            profile
            for profile in self.data.get("profiles") or []
            if str(profile.get("model") or "").strip() == requested
        ]
        if not matches:
            return active
        matches.sort(key=lambda profile: str(profile.get("updated") or profile.get("created") or ""), reverse=True)
        return matches[0]

    def find(self, profile_id_or_name: str) -> dict[str, Any] | None:
        needle = (profile_id_or_name or "").strip()
        for profile in self.data.get("profiles") or []:
            if profile.get("id") == needle or profile.get("name") == needle:
                return profile
        return None

    def upsert(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            name = (payload.get("name") or payload.get("id") or "").strip()
            if not name:
                raise ValueError("profile name is required")
            existing = self.find(payload.get("id") or name)
            current_key = (existing or {}).get("api_key", "")
            api_key = payload.get("api_key")
            if api_key is None or api_key == "":
                api_key = current_key
            profile = {
                "id": (existing or {}).get("id") or safe_profile_id(name),
                "name": name,
                "provider_type": payload.get("provider_type") or "openai-compatible",
                "protocol": payload.get("protocol") or payload.get("wire_api") or "chat",
                "base_url": normalize_base_url(payload.get("base_url") or ""),
                "api_key": api_key or "",
                "model": (payload.get("model") or "").strip(),
                "reasoning_style": payload.get("reasoning_style") or "auto",
                "created": (existing or {}).get("created") or now_iso(),
                "updated": now_iso(),
            }
            if not profile["base_url"]:
                raise ValueError("base_url is required")
            if not profile["model"]:
                raise ValueError("model is required")
            profiles = self.data.setdefault("profiles", [])
            if existing:
                for idx, item in enumerate(profiles):
                    if item.get("id") == existing.get("id"):
                        profiles[idx] = profile
                        break
            else:
                profiles.append(profile)
            self.save()
            return profile

    def delete(self, profile_id_or_name: str) -> dict[str, Any]:
        with self.lock:
            profile = self.find(profile_id_or_name)
            if not profile:
                raise ValueError("profile not found")
            self.data["profiles"] = [p for p in self.data.get("profiles") or [] if p.get("id") != profile.get("id")]
            if self.data.get("active_profile") == profile.get("id"):
                self.data["active_profile"] = ""
            self.save()
            return profile

    def set_active(self, profile: dict[str, Any]) -> None:
        with self.lock:
            self.data["active_profile"] = profile.get("id") or profile.get("name")
            self.save()

    def import_legacy_profiles(self, data: dict[str, Any] | None = None) -> bool:
        target = data if data is not None else self.data
        existing_ids = {p.get("id") for p in target.get("profiles") or []}
        existing_names = {p.get("name") for p in target.get("profiles") or []}
        changed = False
        if not LEGACY_PROVIDER_ROOT.exists():
            return False
        for slot_dir in LEGACY_PROVIDER_ROOT.iterdir():
            if not slot_dir.is_dir():
                continue
            provider_toml = slot_dir / "provider.toml"
            if not provider_toml.exists():
                continue
            try:
                parsed = parse_provider_toml(provider_toml)
                profile_id = safe_profile_id(slot_dir.name)
                profile_text = ""
                profile_path = slot_dir / "profile.toml"
                if profile_path.exists():
                    profile_text = profile_path.read_text(encoding="utf-8-sig", errors="replace")
                model = toml_get_string(profile_text, "model") or read_current_config().get("model") or "gpt-5.5"
                protocol = "responses" if parsed.get("wire_api") == "responses" else "chat"
                candidate = {
                    "id": profile_id,
                    "name": slot_dir.name,
                    "provider_type": "imported",
                    "protocol": protocol,
                    "base_url": normalize_base_url(parsed.get("base_url", "")),
                    "api_key": parsed.get("api_key", ""),
                    "model": model,
                    "reasoning_style": "auto",
                }
                existing = next(
                    (
                        profile
                        for profile in target.get("profiles") or []
                        if profile.get("id") == profile_id or profile.get("name") == slot_dir.name
                    ),
                    None,
                )
                if existing:
                    if existing.get("provider_type") == "imported" and any(existing.get(key) != value for key, value in candidate.items()):
                        created = existing.get("created") or now_iso()
                        existing.update(candidate)
                        existing["created"] = created
                        existing["updated"] = now_iso()
                        changed = True
                    continue
                candidate["created"] = now_iso()
                candidate["updated"] = now_iso()
                target.setdefault("profiles", []).append(candidate)
                existing_ids.add(profile_id)
                existing_names.add(slot_dir.name)
                changed = True
            except Exception as exc:
                log(f"failed to import legacy profile {slot_dir}: {exc}")
        if changed and data is None:
            self.save()
        return changed

    def align_active_to_current_config(self, data: dict[str, Any] | None = None) -> bool:
        target = data if data is not None else self.data
        if target.get("active_profile"):
            return False
        current = read_current_config()
        current_base = normalize_base_url(current.get("base_url", ""))
        current_key = current.get("api_key") or ""
        current_model = current.get("model") or ""
        if not current_base:
            return False
        best: dict[str, Any] | None = None
        for profile in target.get("profiles") or []:
            if normalize_base_url(profile.get("base_url", "")) != current_base:
                continue
            if current_key and profile.get("api_key") and profile.get("api_key") != current_key:
                continue
            best = profile
            if not current_model or profile.get("model") == current_model:
                break
        if not best:
            return False
        target["active_profile"] = best.get("id") or best.get("name")
        if data is None:
            self.save()
        return True


STORE = StateStore(STATE_PATH)


def public_profile(profile: dict[str, Any], active: bool = False) -> dict[str, Any]:
    out = dict(profile)
    out.pop("api_key", None)
    out["api_key_masked"] = mask_secret(profile.get("api_key"))
    out["active"] = active
    return out


def extract_text_from_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                typ = item.get("type")
                if typ in ("input_text", "output_text", "text"):
                    parts.append(str(item.get("text") or ""))
                elif "content" in item:
                    parts.append(extract_text_from_content(item.get("content")))
            else:
                parts.append(str(item))
        return "\n".join([p for p in parts if p])
    return str(content)


def responses_arguments_to_chat(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value if value is not None else {}, ensure_ascii=False)


def flatten_tool_name(namespace: str, name: str) -> str:
    if namespace:
        flat = f"{namespace}__{name}"
    else:
        flat = name
    flat = re.sub(r"[^A-Za-z0-9_-]", "_", flat)
    return flat[:64] or "tool"


def responses_tools_to_chat(tools: Any) -> list[dict[str, Any]]:
    rendered: list[dict[str, Any]] = []
    if not isinstance(tools, list):
        return rendered
    for tool in tools:
        if isinstance(tool, str):
            rendered.append(
                {
                    "type": "function",
                    "function": {
                        "name": flatten_tool_name("", tool),
                        "description": f"Custom Codex tool proxy: {tool}",
                        "parameters": {"type": "object", "properties": {"input": {"type": "string"}}, "required": ["input"]},
                    },
                }
            )
            continue
        if not isinstance(tool, dict):
            continue
        typ = tool.get("type")
        if typ == "function":
            fn = tool.get("function") or {}
            name = fn.get("name") or tool.get("name") or ""
            params = fn.get("parameters") or tool.get("parameters") or {}
            rendered.append(
                {
                    "type": "function",
                    "function": {
                        "name": flatten_tool_name("", str(name)),
                        "description": fn.get("description") or tool.get("description") or "",
                        "parameters": params or {"type": "object", "properties": {}},
                    },
                }
            )
        elif typ == "namespace":
            namespace = str(tool.get("namespace") or tool.get("name") or "")
            for child in tool.get("tools") or []:
                if not isinstance(child, dict):
                    continue
                name = str(child.get("name") or "")
                rendered.append(
                    {
                        "type": "function",
                        "function": {
                            "name": flatten_tool_name(namespace, name),
                            "description": child.get("description") or tool.get("description") or "",
                            "parameters": child.get("parameters") or child.get("input_schema") or {"type": "object", "properties": {}},
                        },
                    }
                )
        else:
            name = str(tool.get("name") or typ or "custom_tool")
            rendered.append(
                {
                    "type": "function",
                    "function": {
                        "name": flatten_tool_name("", name),
                        "description": tool.get("description") or f"Custom Codex tool proxy: {name}",
                        "parameters": {"type": "object", "properties": {"input": {"type": "string"}}, "required": ["input"]},
                    },
                }
            )
    return rendered


def responses_input_to_chat_messages(payload: dict[str, Any]) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    instructions = payload.get("instructions")
    if instructions:
        messages.append({"role": "system", "content": str(instructions)})
    inp = payload.get("input")
    if isinstance(inp, str):
        messages.append({"role": "user", "content": inp})
        return messages
    if not isinstance(inp, list):
        return messages
    pending_reasoning: list[str] = []
    pending_tool_calls: list[dict[str, Any]] = []
    for item in inp:
        if isinstance(item, str):
            messages.append({"role": "user", "content": item})
            continue
        if not isinstance(item, dict):
            continue
        typ = item.get("type")
        role = item.get("role")
        if typ == "message" or role in ("system", "user", "assistant", "developer"):
            content = extract_text_from_content(item.get("content"))
            msg_role = "system" if role == "developer" else (role or "user")
            message: dict[str, Any] = {"role": msg_role, "content": content}
            if pending_reasoning and msg_role == "assistant":
                message["reasoning_content"] = "\n".join(pending_reasoning)
                pending_reasoning.clear()
            messages.append(message)
        elif typ in ("function_call_output", "tool_call_output"):
            call_id = item.get("call_id") or item.get("tool_call_id") or item.get("id") or ""
            messages.append({"role": "tool", "tool_call_id": str(call_id), "content": extract_text_from_content(item.get("output") or item.get("content"))})
        elif typ in ("function_call", "tool_call", "custom_tool_call"):
            name = item.get("name") or item.get("function", {}).get("name") or "tool"
            args = item.get("arguments") or item.get("input") or item.get("function", {}).get("arguments") or {}
            pending_tool_calls.append(
                {
                    "id": str(item.get("call_id") or item.get("id") or f"call_{uuid.uuid4().hex[:12]}"),
                    "type": "function",
                    "function": {"name": flatten_tool_name("", str(name)), "arguments": responses_arguments_to_chat(args)},
                }
            )
        elif typ == "reasoning":
            text = extract_reasoning_text(item)
            if text:
                pending_reasoning.append(text)
    if pending_tool_calls:
        msg: dict[str, Any] = {"role": "assistant", "content": "", "tool_calls": pending_tool_calls}
        if pending_reasoning:
            msg["reasoning_content"] = "\n".join(pending_reasoning)
        messages.append(msg)
    elif pending_reasoning:
        messages.append({"role": "assistant", "content": "", "reasoning_content": "\n".join(pending_reasoning)})
    return messages


def map_tool_choice_to_chat(value: Any) -> Any:
    if value in (None, "", "auto", "required", "none"):
        return value
    if isinstance(value, dict):
        if value.get("type") == "function":
            name = value.get("name") or (value.get("function") or {}).get("name")
            if name:
                return {"type": "function", "function": {"name": flatten_tool_name("", str(name))}}
        if value.get("type") == "tool":
            name = value.get("name")
            if name:
                return {"type": "function", "function": {"name": flatten_tool_name("", str(name))}}
    return "auto"


def responses_to_chat_request(payload: dict[str, Any], profile: dict[str, Any]) -> dict[str, Any]:
    model = profile.get("model") or payload.get("model")
    result: dict[str, Any] = {
        "model": model,
        "messages": responses_input_to_chat_messages(payload),
        "stream": bool(payload.get("stream")),
    }
    if "temperature" in payload:
        result["temperature"] = payload["temperature"]
    if "top_p" in payload:
        result["top_p"] = payload["top_p"]
    if "max_output_tokens" in payload:
        result["max_tokens"] = payload["max_output_tokens"]
    elif "max_tokens" in payload:
        result["max_tokens"] = payload["max_tokens"]
    if "stop" in payload:
        result["stop"] = payload["stop"]
    if "parallel_tool_calls" in payload:
        result["parallel_tool_calls"] = payload["parallel_tool_calls"]
    tools = responses_tools_to_chat(payload.get("tools"))
    if tools:
        result["tools"] = tools
    if "tool_choice" in payload:
        choice = map_tool_choice_to_chat(payload.get("tool_choice"))
        if choice is not None:
            result["tool_choice"] = choice
    reasoning = payload.get("reasoning")
    if isinstance(reasoning, dict):
        effort = reasoning.get("effort")
        if effort:
            result["reasoning_effort"] = effort
            result["reasoning"] = {"effort": effort}
        result["enable_thinking"] = effort not in (None, "none", "minimal")
    return result


def split_think_block(text: str) -> tuple[str, str]:
    if not text:
        return "", ""
    m = re.match(r"(?is)^\s*<think>\s*(.*?)\s*</think>\s*(.*)$", text)
    if m:
        return m.group(1).strip(), m.group(2)
    return "", text


def extract_reasoning_text(value: Any) -> str:
    if not isinstance(value, dict):
        return ""
    for key in ("reasoning_content", "reasoning", "reasoning_details"):
        found = value.get(key)
        if isinstance(found, str):
            return found
        if isinstance(found, dict):
            for nested in ("summary", "text", "content", "reasoning_content"):
                if isinstance(found.get(nested), str):
                    return found[nested]
        if isinstance(found, list):
            parts = [extract_reasoning_text(x) for x in found if isinstance(x, dict)]
            joined = "\n".join([p for p in parts if p])
            if joined:
                return joined
    summary = value.get("summary")
    if isinstance(summary, list):
        parts = [str(x.get("text") or "") for x in summary if isinstance(x, dict)]
        return "\n".join([p for p in parts if p])
    if value.get("type") == "reasoning":
        for key in ("content", "text"):
            found = value.get(key)
            if isinstance(found, str):
                return found
    return ""


def chat_message_reasoning(message: dict[str, Any]) -> tuple[str, str]:
    reasoning = extract_reasoning_text(message)
    content = message.get("content") or ""
    if isinstance(content, list):
        content = extract_text_from_content(content)
    content = str(content or "")
    if not reasoning:
        reasoning, content = split_think_block(content)
    return reasoning, content


def response_shell(model: str, response_id: str | None = None, status: str = "completed") -> dict[str, Any]:
    return {
        "id": response_id or f"resp_{uuid.uuid4().hex}",
        "object": "response",
        "created_at": int(time.time()),
        "status": status,
        "error": None,
        "incomplete_details": None,
        "instructions": None,
        "max_output_tokens": None,
        "model": model,
        "output": [],
        "parallel_tool_calls": True,
        "previous_response_id": None,
        "reasoning": None,
        "store": False,
        "temperature": None,
        "text": {"format": {"type": "text"}},
        "tool_choice": "auto",
        "tools": [],
        "top_p": None,
        "truncation": "disabled",
        "usage": None,
        "user": None,
        "metadata": {},
    }


def chat_completion_to_response(payload: dict[str, Any], model: str) -> dict[str, Any]:
    response_id = payload.get("id") or f"resp_{uuid.uuid4().hex}"
    response = response_shell(model, response_id)
    response["created_at"] = payload.get("created") or int(time.time())
    choices = payload.get("choices") or []
    message = (choices[0].get("message") if choices and isinstance(choices[0], dict) else {}) or {}
    reasoning, content = chat_message_reasoning(message)
    output: list[dict[str, Any]] = []
    if reasoning:
        output.append(
            {
                "id": f"rs_{uuid.uuid4().hex[:24]}",
                "type": "reasoning",
                "status": "completed",
                "reasoning_content": reasoning,
                "summary": [{"type": "summary_text", "text": reasoning}],
            }
        )
    if content:
        output.append(
            {
                "id": f"msg_{uuid.uuid4().hex[:24]}",
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": content, "annotations": []}],
            }
        )
    for tool_call in message.get("tool_calls") or []:
        if not isinstance(tool_call, dict):
            continue
        fn = tool_call.get("function") or {}
        output.append(
            {
                "id": f"fc_{uuid.uuid4().hex[:24]}",
                "type": "function_call",
                "status": "completed",
                "call_id": str(tool_call.get("id") or f"call_{uuid.uuid4().hex[:12]}"),
                "name": str(fn.get("name") or "tool"),
                "arguments": str(fn.get("arguments") or "{}"),
            }
        )
    response["output"] = output
    response["usage"] = payload.get("usage")
    return response


def sse_event(event_type: str, data: dict[str, Any]) -> bytes:
    if "type" not in data:
        data = {"type": event_type, **data}
    return f"event: {event_type}\ndata: {json_dumps(data)}\n\n".encode("utf-8")


def iter_sse_data(lines: Iterable[bytes]) -> Iterable[dict[str, Any]]:
    event_lines: list[str] = []
    for raw in lines:
        line = raw.decode("utf-8", errors="replace").strip("\r\n")
        if not line:
            if event_lines:
                data = "\n".join(event_lines)
                event_lines.clear()
                if data.strip() == "[DONE]":
                    break
                try:
                    yield json.loads(data)
                except Exception:
                    pass
            continue
        if line.startswith("data:"):
            event_lines.append(line[5:].strip())
    if event_lines:
        data = "\n".join(event_lines)
        if data.strip() != "[DONE]":
            try:
                yield json.loads(data)
            except Exception:
                pass


def iter_chat_sse_to_responses(lines: Iterable[bytes], model: str) -> Iterable[bytes]:
    response_id = f"resp_{uuid.uuid4().hex}"
    message_id = f"msg_{uuid.uuid4().hex[:24]}"
    reasoning_id = f"rs_{uuid.uuid4().hex[:24]}"
    response = response_shell(model, response_id, "in_progress")
    yield sse_event("response.created", {"response": response})
    message_started = False
    content_started = False
    reasoning_started = False
    output_index = 0
    text_buffer: list[str] = []
    reasoning_buffer: list[str] = []
    tool_states: dict[int, dict[str, Any]] = {}
    usage = None
    for chunk in iter_sse_data(lines):
        usage = chunk.get("usage") or usage
        choices = chunk.get("choices") or []
        if not choices:
            continue
        delta = choices[0].get("delta") or {}
        reason_delta = delta.get("reasoning_content") or delta.get("reasoning")
        if isinstance(reason_delta, dict):
            reason_delta = extract_reasoning_text(reason_delta)
        if reason_delta:
            if not reasoning_started:
                reasoning_started = True
                yield sse_event(
                    "response.output_item.added",
                    {"output_index": output_index, "item": {"id": reasoning_id, "type": "reasoning", "status": "in_progress", "summary": []}},
                )
                yield sse_event(
                    "response.reasoning_summary_part.added",
                    {"item_id": reasoning_id, "output_index": output_index, "summary_index": 0, "part": {"type": "summary_text", "text": ""}},
                )
            reasoning_buffer.append(str(reason_delta))
            yield sse_event(
                "response.reasoning_summary_text.delta",
                {"item_id": reasoning_id, "output_index": output_index, "summary_index": 0, "delta": str(reason_delta)},
            )
        content = delta.get("content")
        if isinstance(content, str) and content:
            if not message_started:
                if reasoning_started:
                    reasoning_text = "".join(reasoning_buffer)
                    yield sse_event("response.reasoning_summary_text.done", {"item_id": reasoning_id, "output_index": output_index, "summary_index": 0, "text": reasoning_text})
                    yield sse_event("response.output_item.done", {"output_index": output_index, "item": {"id": reasoning_id, "type": "reasoning", "status": "completed", "reasoning_content": reasoning_text, "summary": [{"type": "summary_text", "text": reasoning_text}]}})
                    output_index += 1
                    reasoning_started = False
                message_started = True
                yield sse_event("response.output_item.added", {"output_index": output_index, "item": {"id": message_id, "type": "message", "status": "in_progress", "role": "assistant", "content": []}})
                yield sse_event("response.content_part.added", {"item_id": message_id, "output_index": output_index, "content_index": 0, "part": {"type": "output_text", "text": "", "annotations": []}})
                content_started = True
            text_buffer.append(content)
            yield sse_event("response.output_text.delta", {"item_id": message_id, "output_index": output_index, "content_index": 0, "delta": content})
        for call in delta.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            idx = int(call.get("index") or 0)
            state = tool_states.setdefault(idx, {"id": "", "name": "", "arguments": "", "started": False, "output_index": None, "item_id": f"fc_{uuid.uuid4().hex[:24]}"})
            if call.get("id"):
                state["id"] = str(call["id"])
            fn = call.get("function") or {}
            if fn.get("name"):
                state["name"] += str(fn["name"])
            arg_delta = fn.get("arguments") or ""
            if not state["started"] and (state["name"] or arg_delta):
                if message_started and content_started:
                    text = "".join(text_buffer)
                    yield sse_event("response.output_text.done", {"item_id": message_id, "output_index": output_index, "content_index": 0, "text": text})
                    yield sse_event("response.content_part.done", {"item_id": message_id, "output_index": output_index, "content_index": 0, "part": {"type": "output_text", "text": text, "annotations": []}})
                    yield sse_event("response.output_item.done", {"output_index": output_index, "item": {"id": message_id, "type": "message", "status": "completed", "role": "assistant", "content": [{"type": "output_text", "text": text, "annotations": []}]}})
                    output_index += 1
                    message_started = False
                    content_started = False
                state["started"] = True
                state["output_index"] = output_index
                item = {"id": state["item_id"], "type": "function_call", "status": "in_progress", "call_id": state["id"] or f"call_{uuid.uuid4().hex[:12]}", "name": state["name"] or "tool", "arguments": ""}
                yield sse_event("response.output_item.added", {"output_index": output_index, "item": item})
                output_index += 1
            if arg_delta:
                state["arguments"] += str(arg_delta)
                yield sse_event("response.function_call_arguments.delta", {"item_id": state["item_id"], "output_index": state["output_index"] or 0, "delta": str(arg_delta)})
    if reasoning_started:
        reasoning_text = "".join(reasoning_buffer)
        yield sse_event("response.reasoning_summary_text.done", {"item_id": reasoning_id, "output_index": output_index, "summary_index": 0, "text": reasoning_text})
        yield sse_event("response.output_item.done", {"output_index": output_index, "item": {"id": reasoning_id, "type": "reasoning", "status": "completed", "reasoning_content": reasoning_text, "summary": [{"type": "summary_text", "text": reasoning_text}]}})
        output_index += 1
    if message_started:
        text = "".join(text_buffer)
        yield sse_event("response.output_text.done", {"item_id": message_id, "output_index": output_index, "content_index": 0, "text": text})
        yield sse_event("response.content_part.done", {"item_id": message_id, "output_index": output_index, "content_index": 0, "part": {"type": "output_text", "text": text, "annotations": []}})
        yield sse_event("response.output_item.done", {"output_index": output_index, "item": {"id": message_id, "type": "message", "status": "completed", "role": "assistant", "content": [{"type": "output_text", "text": text, "annotations": []}]}})
    for state in tool_states.values():
        if state.get("started"):
            item = {"id": state["item_id"], "type": "function_call", "status": "completed", "call_id": state["id"] or f"call_{uuid.uuid4().hex[:12]}", "name": state["name"] or "tool", "arguments": state["arguments"] or "{}"}
            yield sse_event("response.function_call_arguments.done", {"item_id": state["item_id"], "output_index": state["output_index"] or 0, "arguments": item["arguments"]})
            yield sse_event("response.output_item.done", {"output_index": state["output_index"] or 0, "item": item})
    final = response_shell(model, response_id, "completed")
    final["usage"] = usage
    yield sse_event("response.completed", {"response": final})
    yield b"data: [DONE]\n\n"


def request_headers(profile: dict[str, Any], extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    key = profile.get("api_key") or ""
    protocol = profile.get("protocol") or "chat"
    if key:
        if protocol == "anthropic":
            headers["x-api-key"] = key
            headers["anthropic-version"] = "2023-06-01"
        else:
            headers["Authorization"] = f"Bearer {key}"
    if extra:
        headers.update(extra)
    return headers


def upstream_json(profile: dict[str, Any], method: str, url: str, payload: Any | None = None, timeout: int = 120) -> tuple[int, dict[str, str], bytes]:
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method.upper(), headers=request_headers(profile))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read()
        return exc.code, dict(exc.headers.items()), body


def parse_models_from_body(body: bytes) -> list[str]:
    try:
        obj = json.loads(body.decode("utf-8", errors="replace"))
    except Exception:
        return []
    models: list[str] = []
    candidates = []
    if isinstance(obj, dict):
        for key in ("data", "models"):
            if isinstance(obj.get(key), list):
                candidates.extend(obj[key])
    elif isinstance(obj, list):
        candidates = obj
    for item in candidates:
        if isinstance(item, str):
            models.append(item)
        elif isinstance(item, dict):
            mid = item.get("id") or item.get("name") or item.get("model")
            if isinstance(mid, str):
                models.append(mid)
    return sorted(set([m for m in models if m]))


def parse_models_from_error(text: str) -> list[str]:
    patterns = [
        r"可用模型[：:]\s*([^\n\r]+)",
        r"available models?[：:]\s*([^\n\r]+)",
        r"supported models?[：:]\s*([^\n\r]+)",
    ]
    models: list[str] = []
    for pattern in patterns:
        for m in re.finditer(pattern, text, re.IGNORECASE):
            tail = m.group(1)
            for part in re.split(r"[,/，、\s]+", tail):
                part = part.strip().strip("`'\".")
                if re.match(r"^[A-Za-z0-9][A-Za-z0-9_.:/@+-]*$", part):
                    models.append(part)
    return sorted(set(models))


def fetch_models(profile: dict[str, Any]) -> dict[str, Any]:
    url = join_url(profile.get("base_url", ""), "/models")
    status, headers, body = upstream_json(profile, "GET", url, None, 45)
    models = parse_models_from_body(body)
    if models:
        return {"ok": True, "status": status, "source": "models", "models": models}
    text = body.decode("utf-8", errors="replace")
    return {"ok": status < 400, "status": status, "source": "models", "models": parse_models_from_error(text), "preview": text[:800]}


def model_catalog() -> dict[str, Any]:
    if not READ_ONLY_TEST_MODE:
        STORE.import_legacy_profiles()
    current = read_current_config()
    active = STORE.active()
    models: list[str] = []
    sources: list[dict[str, Any]] = []
    for value in (current.get("model"), (active or {}).get("model")):
        if value:
            models.append(value)
    models.extend(DEFAULT_MODEL_WHITELIST)
    custom_data = load_json(CUSTOM_MODELS_PATH, {})
    custom_values = custom_data.get("models", []) if isinstance(custom_data, dict) else custom_data
    if isinstance(custom_values, list):
        models.extend(str(value).strip() for value in custom_values if str(value).strip())
    for profile in STORE.profiles():
        model = profile.get("model")
        if model:
            models.append(model)
            sources.append(
                {
                    "name": profile.get("name"),
                    "model": model,
                    "base_url": profile.get("base_url"),
                    "protocol": profile.get("protocol"),
                    "provider_type": profile.get("provider_type"),
                }
            )
    models = sorted(set([m for m in models if m]))
    if not READ_ONLY_TEST_MODE:
        sync_model_cache(models)
    return {
        "status": "ok",
        "model": (active or {}).get("model") or current.get("model") or (models[0] if models else ""),
        "default_model": current.get("model") or (models[0] if models else ""),
        "model_provider": "custom",
        "provider_name": "Codex Provider Plus",
        "models": models,
        "sources": sources,
        "responses_api": {"status": "ok", "message": "Injected by Codex Provider Plus"},
    }


def sync_model_cache(models: list[str]) -> None:
    """Add configured provider models to the local Codex picker cache."""
    global MODEL_CACHE_LAST_WRITE_MONOTONIC
    if not models or not MODELS_CACHE_PATH.exists():
        return
    with MODEL_CACHE_LOCK:
        cache = load_json(MODELS_CACHE_PATH, {})
        if not isinstance(cache, dict) or not isinstance(cache.get("models"), list):
            return
        entries = cache["models"]
        existing = {str(item.get("slug")) for item in entries if isinstance(item, dict) and item.get("slug")}
        template = next((item for item in entries if isinstance(item, dict) and str(item.get("slug", "")).startswith("gpt-")), None)
        if not template:
            return
        additions = []
        for model in models:
            model = str(model).strip()
            if not model or model in existing:
                continue
            item = copy.deepcopy(template)
            item["slug"] = model
            item["display_name"] = model
            item["description"] = "Custom provider model managed by Codex Provider Plus."
            item["visibility"] = "list"
            item["supported_in_api"] = True
            item["upgrade"] = None
            item["availability_nux"] = None
            item["priority"] = 100
            entries.append(item)
            existing.add(model)
            additions.append(model)
        # Codex validates both the whole CLI version and a five-minute cache
        # freshness window. Refresh at most once every four minutes so the
        # picker stays valid without rewriting the 1 MB cache on every poll.
        version = detect_codex_cache_version()
        metadata_changed = cache.get("client_version") != version
        now_monotonic = time.monotonic()
        refresh_due = now_monotonic - MODEL_CACHE_LAST_WRITE_MONOTONIC >= MODEL_CACHE_REFRESH_SECONDS
        cache["client_version"] = version
        cache["fetched_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if additions or metadata_changed or refresh_due:
            backup = MODELS_CACHE_PATH.with_name(MODELS_CACHE_PATH.name + ".bak.provider-plus")
            if not backup.exists():
                shutil.copy2(MODELS_CACHE_PATH, backup)
            atomic_write_json(MODELS_CACHE_PATH, cache)
            MODEL_CACHE_LAST_WRITE_MONOTONIC = now_monotonic
            log(
                f"synchronized models_cache.json for Codex {version}; "
                f"added {len(additions)} models: {', '.join(additions) if additions else '(none)'}"
            )


def detect_codex_cache_version() -> str:
    """Return the whole Codex CLI version used by models-cache validation."""
    override = str(os.environ.get("CODEX_PROVIDER_PLUS_CACHE_VERSION") or "").strip()
    if re.fullmatch(r"\d+\.\d+\.\d+", override):
        return override
    candidates = [shutil.which("codex"), str(Path.home() / ".local" / "bin" / "codex.cmd")]
    for candidate in candidates:
        if not candidate or not Path(candidate).exists():
            continue
        try:
            if os.name == "nt" and candidate.lower().endswith((".cmd", ".bat")):
                command = ["cmd.exe", "/d", "/c", candidate, "--version"]
            else:
                command = [candidate, "--version"]
            completed = subprocess.run(command, capture_output=True, text=True, timeout=8, check=False)
            match = re.search(r"(\d+\.\d+\.\d+)", (completed.stdout or "") + "\n" + (completed.stderr or ""))
            if match:
                return match.group(1)
        except Exception:
            continue
    # Current Desktop 26.715.9868.0 embeds codex-cli 0.145.x.  The environment
    # override above keeps this explicit fallback replaceable after upgrades.
    return "0.145.0"
def codex_route_for_profile(profile: dict[str, Any], relay_port: int) -> tuple[str, str, bool]:
    protocol = profile.get("protocol") or "chat"
    # Responses-compatible providers work best as direct Codex endpoints.
    # Only Chat Completions-style providers need the local response adapter.
    use_relay = protocol != "responses"
    configured_base = f"http://127.0.0.1:{relay_port}/v1" if use_relay else normalize_base_url(profile.get("base_url", ""))
    configured_key = LOCAL_API_KEY if use_relay else (profile.get("api_key") or LOCAL_API_KEY)
    return configured_base, configured_key, use_relay


def apply_profile_to_codex(profile: dict[str, Any], admin_port: int, relay_port: int) -> dict[str, Any]:
    config_backup = backup_file(CONFIG_PATH, "apply")
    auth_backup = backup_file(AUTH_PATH, "apply")
    text = CONFIG_PATH.read_text(encoding="utf-8-sig", errors="replace") if CONFIG_PATH.exists() else ""
    configured_base, configured_key, use_relay = codex_route_for_profile(profile, relay_port)
    model = profile.get("model") or "gpt-5.5"
    text = set_root_string(text, "model_provider", "custom")
    text = set_root_string(text, "model", model)
    text = set_section_string(text, "profiles.custom", "model_provider", "custom")
    text = set_section_string(text, "profiles.custom", "model", model)
    text = set_section_bool(text, "profiles.custom", "disable_response_storage", True)
    text = set_section_string(text, "model_providers.custom", "name", "custom")
    text = set_section_string(text, "model_providers.custom", "wire_api", "responses")
    text = set_section_bool(text, "model_providers.custom", "requires_openai_auth", False)
    text = set_section_string(text, "model_providers.custom", "base_url", configured_base)
    text = set_section_string(text, "model_providers.custom", "api_key", configured_key)
    text = set_section_string(text, "model_providers.custom", "env_key", "OPENAI_API_KEY")
    atomic_write_text(CONFIG_PATH, text)
    auth = {"auth_mode": "apikey", "OPENAI_API_KEY": configured_key}
    atomic_write_json(AUTH_PATH, auth)
    STORE.set_active(profile)
    return {
        "ok": True,
        "config_backup": config_backup,
        "auth_backup": auth_backup,
        "codex_base_url": configured_base,
        "codex_api_key_masked": mask_secret(configured_key),
        "model": model,
        "wire_api": "responses",
        "relay_required": use_relay,
    }


def normalize_responses_request(profile: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    result = dict(payload)
    profile_model = str(profile.get("model") or "").strip()
    if profile_model:
        result["model"] = profile_model
    model = str(result.get("model") or "").lower()
    if model.startswith("claude-"):
        removed_reasoning = result.pop("reasoning", None)
        result.pop("reasoning_effort", None)
        if removed_reasoning is not None:
            log(f"removed incompatible Claude reasoning payload for {model}")
    return result


def proxy_responses(profile: dict[str, Any], payload: dict[str, Any], handler: BaseHTTPRequestHandler) -> None:
    protocol = profile.get("protocol") or "chat"
    if protocol == "responses":
        url = join_url(profile.get("base_url", ""), "/responses")
        normalized_payload = normalize_responses_request(profile, payload)
        forward_stream(profile, url, normalized_payload, handler, expect_sse=bool(normalized_payload.get("stream")))
        return
    chat_payload = responses_to_chat_request(payload, profile)
    url = join_url(profile.get("base_url", ""), "/chat/completions")
    if chat_payload.get("stream"):
        req = urllib.request.Request(url, data=json.dumps(chat_payload, ensure_ascii=False).encode("utf-8"), method="POST", headers=request_headers(profile, {"Accept": "text/event-stream"}))
        try:
            resp = urllib.request.urlopen(req, timeout=300)
            handler.send_response(resp.status)
            handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
            handler.send_header("Cache-Control", "no-cache")
            handler.send_header("Connection", "keep-alive")
            handler.end_headers()
            for chunk in iter_chat_sse_to_responses(resp, profile.get("model") or chat_payload.get("model") or "unknown"):
                handler.wfile.write(chunk)
                handler.wfile.flush()
        except urllib.error.HTTPError as exc:
            send_json(handler, {"error": {"message": exc.read().decode("utf-8", errors="replace"), "type": "upstream_error"}}, exc.code)
        return
    status, headers, body = upstream_json(profile, "POST", url, chat_payload, 300)
    if status >= 400:
        send_raw(handler, body, status, headers.get("Content-Type") or "application/json; charset=utf-8")
        return
    try:
        chat_obj = json.loads(body.decode("utf-8", errors="replace"))
        response = chat_completion_to_response(chat_obj, profile.get("model") or chat_payload.get("model") or "unknown")
        send_json(handler, response, 200)
    except Exception as exc:
        send_json(handler, {"error": {"message": f"chat-to-responses conversion failed: {exc}", "type": "adapter_error"}}, 502)


def forward_stream(profile: dict[str, Any], url: str, payload: dict[str, Any], handler: BaseHTTPRequestHandler, expect_sse: bool) -> None:
    headers = request_headers(profile, {"Accept": "text/event-stream" if expect_sse else "application/json"})
    req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            handler.send_response(resp.status)
            ctype = resp.headers.get("Content-Type") or ("text/event-stream; charset=utf-8" if expect_sse else "application/json; charset=utf-8")
            handler.send_header("Content-Type", ctype)
            handler.send_header("Cache-Control", "no-cache" if expect_sse else "no-store")
            handler.end_headers()
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                handler.wfile.write(chunk)
                handler.wfile.flush()
    except urllib.error.HTTPError as exc:
        send_raw(handler, exc.read(), exc.code, exc.headers.get("Content-Type") or "application/json; charset=utf-8")


def send_raw(handler: BaseHTTPRequestHandler, body: bytes, status: int = 200, content_type: str = "application/octet-stream") -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.end_headers()
    handler.wfile.write(body)


def send_json(handler: BaseHTTPRequestHandler, obj: Any, status: int = 200) -> None:
    send_raw(handler, (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8"), status, "application/json; charset=utf-8")


def read_body_json(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    length = int(handler.headers.get("Content-Length") or "0")
    raw = handler.rfile.read(length) if length else b"{}"
    if not raw:
        return {}
    return json.loads(raw.decode("utf-8-sig"))


HTML = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Codex Provider Plus</title>
<style>
:root{--bg:#f4efe7;--ink:#211b16;--muted:#716358;--card:#fffaf2;--line:#d6c4ae;--accent:#0f766e;--bad:#b42318;--warn:#a15c07;--ok:#176b3a}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(circle at 15% 0,#fff7db 0,transparent 36%),linear-gradient(135deg,#f2eadf,#e6efe9);color:var(--ink);font-family:"Microsoft YaHei UI","Segoe UI",sans-serif}
main{max-width:1240px;margin:0 auto;padding:26px}.top{display:flex;gap:16px;align-items:flex-start;justify-content:space-between}.badge{border:1px solid var(--line);background:#fffdf8;padding:8px 12px;border-radius:999px;color:var(--muted)}
h1{margin:0;font-size:32px;letter-spacing:-.03em}.sub{color:var(--muted);max-width:850px;line-height:1.6}.layout{display:grid;grid-template-columns:360px 1fr;gap:18px}.card{background:rgba(255,250,242,.92);border:1px solid var(--line);box-shadow:0 18px 60px rgba(92,64,32,.12);border-radius:22px;padding:18px}
.toolbar,.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}input,select,textarea{width:100%;border:1px solid var(--line);background:#fffdf8;color:var(--ink);border-radius:12px;padding:10px 12px;font:inherit}textarea{min-height:170px;font-family:Consolas,monospace}
button{border:0;border-radius:12px;background:var(--accent);color:white;padding:10px 14px;cursor:pointer;font-weight:650}.secondary{background:#5b5148}.danger{background:var(--bad)}.warn{background:var(--warn)}.good{background:var(--ok)}
.slots{display:grid;gap:10px;max-height:620px;overflow:auto;margin:12px 0}.slot{border:1px solid var(--line);border-radius:16px;padding:12px;background:#fffdf8;cursor:pointer}.slot.active{border-color:var(--accent);box-shadow:inset 0 0 0 2px rgba(15,118,110,.15)}.name{display:flex;justify-content:space-between;gap:8px;font-weight:750}.meta{color:var(--muted);font-size:12px;word-break:break-all;margin-top:4px}.pill{font-size:11px;padding:3px 8px;border-radius:999px;background:#e7d8c4;color:#5b5148}.pill.on{background:#d6f4df;color:#176b3a}.grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}.span{grid-column:1/-1}.kv{display:grid;grid-template-columns:110px 1fr;gap:8px;margin:6px 0;word-break:break-all}.status{white-space:pre-wrap;margin-top:12px;color:var(--muted)}label{display:block;font-weight:700;margin:8px 0 6px}.warnbox{background:#fff3cd;border:1px solid #eed488;border-radius:14px;padding:12px;color:#6b4b00}@media(max-width:900px){main{padding:14px}.layout{grid-template-columns:1fr}.grid{grid-template-columns:1fr}.top{display:block}}
</style></head><body><main>
<div class="top"><div><h1>Codex Provider Plus</h1><p class="sub">独立非 GPT provider 管理器。Responses 槽位可直连；Chat Completions/OpenAI-compatible 槽位会通过本机 chat-to-responses adapter 暴露给 Codex，Codex 配置始终写入 <code>wire_api = "responses"</code>。</p></div><div class="badge">127.0.0.1 only</div></div>
<section class="layout"><aside class="card"><h2>槽位</h2><div class="toolbar"><input id="filter" placeholder="搜索槽位 / 模型 / URL" oninput="renderSlots()"><button class="secondary" onclick="newProfile()">新建</button></div><div id="slots" class="slots"></div><div class="row"><button class="secondary" onclick="loadStatus()">刷新</button><button class="secondary" onclick="importLegacy()">导入旧槽位</button><button class="secondary" onclick="exportProfiles()">导出</button></div><div class="status" id="status">准备就绪</div></aside>
<section class="card"><h2>编辑</h2><div id="current"></div><div class="grid">
<div><label>槽位名</label><input id="name" placeholder="claude / deepseek / gemini"></div>
<div><label>协议</label><select id="protocol" onchange="renderPreview()"><option value="chat">Chat Completions / OpenAI-compatible</option><option value="responses">Responses API</option></select></div>
<div class="span"><label>Base URL</label><input id="base_url" placeholder="https://example.com/v1" oninput="renderPreview()"></div>
<div><label>Model</label><input id="model" list="models" placeholder="claude-sonnet-4-6 / deepseek-chat / gemini-2.5-pro / mimo-v2.5-pro" oninput="renderPreview()"><datalist id="models"></datalist></div>
<div><label>API Key</label><input id="api_key" type="password" placeholder="留空则沿用该槽位已保存 key"></div>
<div><label>Reasoning Style</label><select id="reasoning_style"><option value="auto">auto</option><option value="deepseek">deepseek</option><option value="qwen">qwen</option><option value="openrouter">openrouter</option><option value="none">none</option></select></div>
<div><label>Provider Type</label><input id="provider_type" value="openai-compatible" placeholder="openai-compatible / deepseek / claude / gemini"></div>
<div class="span warnbox" id="compat"></div>
<div class="span"><label>Codex 写入预览</label><textarea id="preview" readonly></textarea></div>
</div><div class="row"><button class="good" onclick="saveProfile()">保存槽位</button><button onclick="applyProfile()">应用到 Codex</button><button class="secondary" onclick="fetchModels()">获取 /models</button><button class="secondary" onclick="probeModels()">探测模型</button><button class="secondary" onclick="testProfile()">测试</button><button class="secondary" onclick="toggleKey()">显示/隐藏 Key</button><button class="danger" onclick="deleteProfile()">删除</button></div><small>应用会先备份 config.toml/auth.json。Chat Completions 槽位需要本窗口保持运行；Responses 槽位默认直连上游。</small></section></section>
</main><script>
const $=id=>document.getElementById(id);let state={profiles:[],current:{},selected:"",models:[]};
function esc(s){return String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]))}
function msg(t){$("status").textContent=t}
async function api(path,body){const r=await fetch(path,{method:body?"POST":"GET",headers:{"Content-Type":"application/json"},body:body?JSON.stringify(body):undefined});const j=await r.json();if(!r.ok||j.ok===false)throw new Error(j.error||j.message||r.statusText);return j}
function form(){return{id:state.selected,name:$("name").value.trim(),protocol:$("protocol").value,base_url:$("base_url").value.trim(),model:$("model").value.trim(),api_key:$("api_key").value.trim(),reasoning_style:$("reasoning_style").value,provider_type:$("provider_type").value.trim()||"openai-compatible"}}
function renderPreview(){const f=form(), relay=`http://127.0.0.1:${state.relay_port||18081}/v1`, useRelay=f.protocol!=="responses", base=useRelay?relay:f.base_url, key=useRelay?"sk-codex-provider-plus-local":(f.api_key?"[新 key]":"[槽位 key]");$("compat").textContent=useRelay?"Chat Completions 将由本机 adapter 转成 Responses 给 Codex；支持 DeepSeek/Gemini/Claude/Mimo 等 OpenAI-compatible 网关。":"Responses 槽位会直连上游；模型名可直接填写非 GPT 名称。";$("preview").value=`model_provider = "custom"\nmodel = "${f.model||""}"\n\n[profiles.custom]\nmodel_provider = "custom"\nmodel = "${f.model||""}"\ndisable_response_storage = true\n\n[model_providers.custom]\nname = "custom"\nwire_api = "responses"\nrequires_openai_auth = false\nbase_url = "${base||""}"\napi_key = "${key}"\nenv_key = "OPENAI_API_KEY"\n`}
function fill(p){state.selected=p?.id||"";$("name").value=p?.name||"";$("protocol").value=p?.protocol||"chat";$("base_url").value=p?.base_url||"";$("model").value=p?.model||"";$("api_key").value="";$("reasoning_style").value=p?.reasoning_style||"auto";$("provider_type").value=p?.provider_type||"openai-compatible";renderSlots();renderPreview()}
function renderSlots(){const q=$("filter").value.toLowerCase().trim();const rows=state.profiles.filter(p=>!q||`${p.name} ${p.model} ${p.base_url} ${p.protocol}`.toLowerCase().includes(q));$("slots").innerHTML=rows.map(p=>`<div class="slot ${p.id===state.selected?"active":""}" onclick="selectProfile('${encodeURIComponent(p.id)}')"><div class=name><span>${esc(p.name)}</span><span class="pill ${p.active?"on":""}">${p.active?"当前":esc(p.protocol)}</span></div><div class=meta>${esc(p.model)} - ${esc(p.api_key_masked)} - ${esc(p.provider_type)}</div><div class=meta>${esc(p.base_url)}</div><div class=meta>updated ${esc(p.updated)}</div></div>`).join("")||"<div class=meta>没有槽位</div>"}
function mergeModels(models){if(!models||!models.length)return;state.models=Array.isArray(state.models)?state.models:[];state.models=[...new Set([...models,...state.models])];$("models").innerHTML=state.models.map(m=>`<option value="${esc(m)}">`).join("");if(!$("model").value){$("model").value=state.models[0];renderPreview()}}
async function loadStatus(){try{const j=await api("/api/status");const selected=state.selected||"";const models=Array.isArray(state.models)?state.models:[];state={...j,selected,models,profiles:j.profiles||[]};mergeModels(["gpt-5.5","claude-sonnet-4-6","claude-opus-4-7","deepseek-chat","deepseek-reasoner","gemini-2.5-pro","gemini-2.5-flash","mimo-v2.5-pro","kimi-k2","qwen3-coder-plus"]);$("current").innerHTML=`<div class=kv><b>当前模型</b><code>${esc(j.current.model)}</code></div><div class=kv><b>Base URL</b><code>${esc(j.current.base_url)}</code></div><div class=kv><b>Key</b><code>${esc(j.current.api_key_masked)}</code></div><div class=kv><b>Relay</b><code>http://127.0.0.1:${j.relay_port}/v1</code></div>`;if(!state.selected){fill(state.profiles.find(p=>p.active)||state.profiles[0]||{})}else{const p=state.profiles.find(x=>x.id===state.selected);if(p)fill(p);else renderSlots()}msg("状态已刷新")}catch(e){msg("错误："+e.message)}}
function selectProfile(id){const p=state.profiles.find(x=>x.id===decodeURIComponent(id));if(p)fill(p)}
function newProfile(){fill({protocol:"chat",provider_type:"openai-compatible",reasoning_style:"auto"})}
async function saveProfile(){try{const f=form();if(!f.name)return msg("槽位名不能为空");if(!f.base_url)return msg("Base URL 不能为空");if(!f.model)return msg("Model 不能为空");const j=await api("/api/profile/save",f);state.selected=j.profile.id;msg("已保存槽位："+j.profile.name);await loadStatus()}catch(e){msg("错误："+e.message)}}
async function applyProfile(){try{let f=form();if(!$("api_key").value.trim()){const p=state.profiles.find(x=>x.id===state.selected);if(p)f.id=p.id}const saved=await api("/api/profile/save",f);state.selected=saved.profile.id;const j=await api("/api/apply",{id:state.selected});msg(`已应用到 Codex：${j.model}\nbase_url=${j.codex_base_url}\nconfig backup=${j.config_backup}\nauth backup=${j.auth_backup}`);await loadStatus()}catch(e){msg("错误："+e.message)}}
async function deleteProfile(){try{if(!state.selected)return msg("请先选择槽位");if(!confirm("删除当前槽位？"))return;const j=await api("/api/profile/delete",{id:state.selected});msg("已删除："+j.profile.name);state.selected="";await loadStatus()}catch(e){msg("错误："+e.message)}}
async function fetchModels(){try{const f=form();msg("正在获取 /models...");const j=await api("/api/models",f);mergeModels(j.models);msg(j.models?.length?`获取到 ${j.models.length} 个模型`:`未解析到模型：${j.preview||""}`)}catch(e){msg("错误："+e.message)}}
async function probeModels(){try{const f=form();msg("正在用错误模型探测可用模型...");const j=await api("/api/probe",f);mergeModels(j.models);msg(j.models?.length?`解析到 ${j.models.length} 个模型：${j.models.join(", ")}`:`未解析到模型：${j.preview||""}`)}catch(e){msg("错误："+e.message)}}
async function testProfile(){try{const f=form();msg("正在测试...");const j=await api("/api/test",f);mergeModels(j.models);msg(j.ok?`测试成功 HTTP ${j.status}`:`测试失败 HTTP ${j.status}: ${j.preview||j.error||""}`)}catch(e){msg("错误："+e.message)}}
async function importLegacy(){try{const j=await api("/api/import-legacy",{});msg(`导入完成：changed=${j.changed}`);await loadStatus()}catch(e){msg("错误："+e.message)}}
async function exportProfiles(){const j=await api("/api/export");const blob=new Blob([JSON.stringify(j,null,2)],{type:"application/json"});const a=document.createElement("a");a.href=URL.createObjectURL(blob);a.download="codex-provider-plus-profiles.json";a.click();URL.revokeObjectURL(a.href);msg("已导出，文件包含 API Key")}
function toggleKey(){const el=$("api_key");el.type=el.type==="password"?"text":"password"};loadStatus();
</script></body></html>"""


INJECT_JS = r"""
(() => {
  if (window.__codexProviderPlusModelUnlockInstalled) return;
  window.__codexProviderPlusModelUnlockInstalled = true;
  const helperBase = window.__CODEX_PROVIDER_PLUS_HELPER__ || "http://127.0.0.1:17856";
  const catalogStorageKey = "codex-provider-plus-model-catalog-v1";
  const reloadStorageKey = "codex-provider-plus-model-catalog-reload-v1";
  let catalog = { models: [], model: "", default_model: "", provider_name: "Codex Provider Plus" };
  try {
    const stored = JSON.parse(sessionStorage.getItem(catalogStorageKey) || "null");
    if (stored && typeof stored === "object" && Array.isArray(stored.models)) catalog = stored;
  } catch {}
  let lastLoad = 0;
  let refreshInFlight = false;

  function unique(values) {
    return [...new Set((values || []).map((value) => String(value || "").trim()).filter(Boolean))];
  }

  function catalogSignature(value) {
    return unique([value?.model, value?.default_model, ...(value?.models || [])]).sort().join("\n");
  }

  function persistCatalog(value) {
    try { sessionStorage.setItem(catalogStorageKey, JSON.stringify(value)); } catch {}
  }

  async function loadCatalog(force = false) {
    const embedded = window.__CODEX_PROVIDER_PLUS_MODEL_CATALOG__;
    if (embedded && typeof embedded === "object" && Array.isArray(embedded.models) && embedded.models.length) {
      catalog = { ...embedded, models: unique([...(catalog.models || []), ...(embedded.models || [])]) };
      catalog.models = unique([catalog.model, catalog.default_model, ...(catalog.models || [])]);
      window.__codexProviderPlusModelCatalog = catalog;
      persistCatalog(catalog);
      lastLoad = Date.now();
      if (!force) return catalog;
    }
    if (!force && Date.now() - lastLoad < 8000 && catalog.models.length) return catalog;
    try {
      const previousSignature = catalogSignature(catalog);
      const response = await originalFetch(`${helperBase}/codex-model-catalog`, { cache: "no-store" });
      const data = await originalJson.call(response);
      catalog = data && typeof data === "object" ? data : catalog;
      catalog.models = unique([catalog.model, catalog.default_model, ...(catalog.models || [])]);
      const nextSignature = catalogSignature(catalog);
      persistCatalog(catalog);
      if (lastLoad && previousSignature !== nextSignature && sessionStorage.getItem(reloadStorageKey) !== nextSignature) {
        sessionStorage.setItem(reloadStorageKey, nextSignature);
        setTimeout(() => location.reload(), 100);
      }
      lastLoad = Date.now();
    } catch (error) {
      if (embedded && typeof embedded === "object" && Array.isArray(embedded.models)) {
        catalog = embedded;
        catalog.models = unique([catalog.model, catalog.default_model, ...(catalog.models || [])]);
        window.__codexProviderPlusModelCatalog = catalog;
        persistCatalog(catalog);
        lastLoad = Date.now();
        return catalog;
      }
      console.warn("[ProviderPlus] model catalog load failed", error);
    }
    window.__codexProviderPlusModelCatalog = catalog;
    return catalog;
  }

  function modelDescriptor(model) {
    return {
      model,
      slug: model,
      id: model,
      name: model,
      display_name: model,
      displayName: model,
      title: model,
      description: catalog.provider_name || "Custom provider model",
      isDefault: model === (catalog.default_model || catalog.model),
      enabled: true,
      available: true,
      hidden: false,
      supports: { tools: true, reasoning: true },
      feature_requirements: { fast_mode: true },
    };
  }

  function looksLikeModelArray(array) {
    if (!Array.isArray(array)) return false;
    if (array.length === 0) return true;
    return array.some((item) => typeof item === "string" || (item && typeof item === "object" && ("model" in item || "slug" in item || "id" in item || "display_name" in item)));
  }

  function patchStringArray(array, names) {
    if (!Array.isArray(array)) return false;
    if (array.length && !array.every((item) => typeof item === "string")) return false;
    let changed = false;
    for (const name of names) {
      if (!array.includes(name)) {
        array.push(name);
        changed = true;
      }
    }
    return changed;
  }

  function patchObjectArray(array, names) {
    if (!Array.isArray(array)) return false;
    if (!looksLikeModelArray(array)) return false;
    const existing = new Set(array.map((item) => typeof item === "string" ? item : (item && (item.model || item.slug || item.id || item.name))).filter(Boolean));
    let changed = false;
    for (const name of names) {
      if (!existing.has(name)) {
        array.push(modelDescriptor(name));
        changed = true;
      }
    }
    for (const item of array) {
      if (item && typeof item === "object") {
        const name = item.model || item.slug || item.id || item.name;
        if (names.includes(name)) {
          item.hidden = false;
          item.enabled = true;
          item.available = true;
          if (item.feature_requirements && typeof item.feature_requirements === "object") item.feature_requirements.fast_mode = true;
        }
      }
    }
    return changed;
  }

  function patchValue(value, seen = new WeakSet(), depth = 0) {
    const names = unique([catalog.model, catalog.default_model, ...(catalog.models || [])]);
    if (!names.length || !value || depth > 8) return false;
    if (Array.isArray(value)) {
      return patchStringArray(value, names) || patchObjectArray(value, names) || value.map((item) => patchValue(item, seen, depth + 1)).some(Boolean);
    }
    if (typeof value !== "object" || seen.has(value)) return false;
    seen.add(value);
    let changed = false;
    for (const key of ["models", "availableModels", "available_models", "modelSlugs", "model_ids", "modelIds", "data"]) {
      if (Array.isArray(value[key])) {
        changed = patchStringArray(value[key], names) || patchObjectArray(value[key], names) || changed;
      }
    }
    if (Array.isArray(value.hidden_models)) {
      const before = value.hidden_models.length;
      value.hidden_models = value.hidden_models.filter((name) => !names.includes(String(name)));
      changed = changed || value.hidden_models.length !== before;
    }
    if (value.available_models instanceof Set) {
      for (const name of names) {
        if (!value.available_models.has(name)) {
          value.available_models.add(name);
          changed = true;
        }
      }
    }
    for (const child of Object.values(value)) {
      if (child && typeof child === "object") changed = patchValue(child, seen, depth + 1) || changed;
    }
    return changed;
  }

  const originalJson = Response.prototype.json;
  Response.prototype.json = async function providerPlusJson(...args) {
    const data = await originalJson.apply(this, args);
    try {
      await loadCatalog();
      patchValue(data);
    } catch (error) {
      console.warn("[ProviderPlus] response model patch failed", error);
    }
    return data;
  };

  const originalFetch = window.fetch;
  window.fetch = async function providerPlusFetch(...args) {
    const response = await originalFetch.apply(this, args);
    try {
      const url = String(args[0]?.url || args[0] || "");
      if (url.includes("/codex-model-catalog") || url.includes("/models") || url.includes("model")) {
        await loadCatalog(true);
      }
    } catch {}
    return response;
  };

  function patchDomOptions() {
    const names = unique([catalog.model, catalog.default_model, ...(catalog.models || [])]);
    if (!names.length) return;
    for (const select of document.querySelectorAll("select")) {
      const text = `${select.name || ""} ${select.id || ""} ${select.getAttribute("aria-label") || ""}`.toLowerCase();
      if (!text.includes("model") && !Array.from(select.options).some((option) => /^gpt-|claude|deepseek|gemini|mimo|kimi|qwen/i.test(option.value || option.textContent || ""))) continue;
      for (const name of names) {
        if (!Array.from(select.options).some((option) => option.value === name || option.textContent === name)) {
          select.appendChild(new Option(name, name));
        }
      }
    }
  }

  async function refreshCatalogAndDom() {
    if (refreshInFlight) return;
    refreshInFlight = true;
    try {
      await loadCatalog(true);
      patchDomOptions();
    } finally {
      refreshInFlight = false;
    }
  }

  refreshCatalogAndDom().then(() => {
    setInterval(refreshCatalogAndDom, 3000);
    console.info("[ProviderPlus] Codex native model whitelist installed", catalog.models);
  });
})();
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "CodexProviderPlus/1.0"

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type,Authorization")
        self.end_headers()

    def do_GET(self) -> None:
        try:
            parsed_url = urllib.parse.urlparse(self.path)
            path = parsed_url.path
            if path in ("/", "/index.html"):
                send_raw(self, HTML.encode("utf-8"), 200, "text/html; charset=utf-8")
            elif path == "/inject.js":
                script = INJECT_JS.replace("http://127.0.0.1:17856", f"http://127.0.0.1:{getattr(self.server, 'admin_port', 17856)}")
                send_raw(self, script.encode("utf-8"), 200, "application/javascript; charset=utf-8")
            elif path == "/codex-model-catalog":
                catalog = model_catalog()
                catalog["native_injection"] = bool(getattr(self.server, "native_injection", False))
                send_json(self, catalog)
            elif path == "/api/status":
                self.api_status()
            elif path == "/api/export":
                send_json(self, STORE.data)
            elif path == "/v1/models":
                query = urllib.parse.parse_qs(parsed_url.query)
                if "client_version" in query:
                    # Codex app-server expects its rich ModelsResponse schema,
                    # not the OpenAI-compatible {object,data} schema used by
                    # ConfigBox's ordinary /v1/models probe.
                    model_catalog()
                    cache = load_json(MODELS_CACHE_PATH, {})
                    entries = cache.get("models", []) if isinstance(cache, dict) else []
                    send_json(self, {"models": entries if isinstance(entries, list) else []})
                else:
                    profile = STORE.active()
                    if not profile:
                        send_json(self, {"object": "list", "data": []})
                    else:
                        result = fetch_models(profile)
                        data = [{"id": m, "object": "model", "created": 0, "owned_by": profile.get("provider_type") or "custom"} for m in result.get("models", [])]
                        send_json(self, {"object": "list", "data": data})
            else:
                send_json(self, {"error": "not found"}, 404)
        except Exception as exc:
            log(traceback.format_exc())
            send_json(self, {"ok": False, "error": str(exc)}, 500)

    def do_POST(self) -> None:
        try:
            path = urllib.parse.urlparse(self.path).path
            if path == "/v1/responses":
                payload = read_body_json(self)
                requested_model = str(payload.get("model") or "")
                profile = STORE.resolve_model(requested_model)
                if not profile:
                    send_json(self, {"error": {"message": "No active provider-plus profile. Open http://127.0.0.1:17856/ and apply one.", "type": "configuration_error"}}, 400)
                    return
                active = STORE.active()
                if active and profile.get("id") != active.get("id"):
                    log(f"auto-routed model {requested_model} to profile {profile.get('id') or profile.get('name')}")
                proxy_responses(profile, payload, self)
            elif path == "/api/profile/save":
                profile = STORE.upsert(read_body_json(self))
                send_json(self, {"ok": True, "profile": public_profile(profile, profile.get("id") == STORE.data.get("active_profile"))})
            elif path == "/api/profile/delete":
                body = read_body_json(self)
                profile = STORE.delete(body.get("id") or body.get("name") or "")
                send_json(self, {"ok": True, "profile": public_profile(profile)})
            elif path == "/api/apply":
                body = read_body_json(self)
                profile = STORE.find(body.get("id") or body.get("name") or "")
                if not profile:
                    raise ValueError("profile not found")
                result = apply_profile_to_codex(profile, getattr(self.server, "admin_port", 17856), getattr(self.server, "relay_port", 18081))
                send_json(self, result)
            elif path == "/api/models":
                profile = self.profile_from_body(read_body_json(self))
                send_json(self, fetch_models(profile))
            elif path == "/api/probe":
                profile = self.profile_from_body(read_body_json(self))
                payload = {"model": "__codex_provider_plus_probe__", "input": "ping", "max_output_tokens": 1}
                if (profile.get("protocol") or "chat") == "responses":
                    status, headers, body = upstream_json(profile, "POST", join_url(profile["base_url"], "/responses"), payload, 60)
                else:
                    chat_payload = responses_to_chat_request(payload, profile)
                    status, headers, body = upstream_json(profile, "POST", join_url(profile["base_url"], "/chat/completions"), chat_payload, 60)
                text = body.decode("utf-8", errors="replace")
                send_json(self, {"ok": True, "status": status, "models": parse_models_from_error(text), "preview": text[:1000]})
            elif path == "/api/test":
                profile = self.profile_from_body(read_body_json(self))
                protocol = profile.get("protocol") or "chat"
                if protocol == "responses":
                    payload = {"model": profile["model"], "input": "Reply OK only.", "max_output_tokens": 8}
                    status, headers, body = upstream_json(profile, "POST", join_url(profile["base_url"], "/responses"), payload, 90)
                else:
                    payload = {"model": profile["model"], "messages": [{"role": "user", "content": "Reply OK only."}], "max_tokens": 8, "stream": False}
                    status, headers, body = upstream_json(profile, "POST", join_url(profile["base_url"], "/chat/completions"), payload, 90)
                text = body.decode("utf-8", errors="replace")
                send_json(self, {"ok": status < 400, "status": status, "models": parse_models_from_error(text), "preview": text[:1000]})
            elif path == "/api/import-legacy":
                changed = STORE.import_legacy_profiles()
                send_json(self, {"ok": True, "changed": changed})
            elif path == "/api/enable-native-injection":
                self.server.native_injection = True  # type: ignore[attr-defined]
                debug_port = int(getattr(self.server, "debug_port", 19229))
                launch_and_inject_codex(debug_port, getattr(self.server, "admin_port", 17856), stop_existing=True)
                send_json(self, {"ok": True, "native_injection": True, "debug_port": debug_port, "state": "launching"})
            else:
                send_json(self, {"error": "not found"}, 404)
        except Exception as exc:
            log(traceback.format_exc())
            send_json(self, {"ok": False, "error": str(exc)}, 500)

    def profile_from_body(self, body: dict[str, Any]) -> dict[str, Any]:
        profile = dict(body)
        if body.get("id") and not body.get("api_key"):
            existing = STORE.find(body["id"])
            if existing:
                profile = {**existing, **{k: v for k, v in body.items() if v not in (None, "")}}
        if not profile.get("base_url"):
            raise ValueError("base_url is required")
        if not profile.get("model"):
            raise ValueError("model is required")
        profile["base_url"] = normalize_base_url(profile["base_url"])
        profile["protocol"] = profile.get("protocol") or "chat"
        return profile

    def api_status(self) -> None:
        current = read_current_config()
        profiles = []
        active_id = STORE.data.get("active_profile")
        for profile in STORE.profiles():
            profiles.append(public_profile(profile, profile.get("id") == active_id))
        send_json(
            self,
            {
                "ok": True,
                "admin_port": getattr(self.server, "admin_port", 17856),
                "relay_port": getattr(self.server, "relay_port", 18081),
                "debug_port": getattr(self.server, "debug_port", 19229),
                "native_injection": bool(getattr(self.server, "native_injection", False)),
                "current": {**current, "api_key_masked": mask_secret(current.get("api_key"))},
                "profiles": profiles,
            },
        )

    def log_message(self, fmt: str, *args: Any) -> None:
        log(f"{self.client_address[0]} {fmt % args}")


def serve(port: int, admin_port: int, relay_port: int) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.admin_port = admin_port  # type: ignore[attr-defined]
    httpd.relay_port = relay_port  # type: ignore[attr-defined]
    httpd.debug_port = 19229  # type: ignore[attr-defined]
    httpd.native_injection = False  # type: ignore[attr-defined]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    log(f"listening on http://127.0.0.1:{port}")
    return httpd


def find_codex_exe() -> str:
    command = (
        "$p=Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1;"
        "if($p){$e=Join-Path $p.InstallLocation 'app\\Codex.exe'; if(Test-Path $e){Write-Output $e}}"
    )
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=20,
        ).strip()
        if out and Path(out).exists():
            return out
    except Exception as exc:
        log(f"failed to locate Codex package via PowerShell: {exc}")
    candidates = list(Path(r"C:\Program Files\WindowsApps").glob(r"OpenAI.Codex_*\app\Codex.exe"))
    if candidates:
        return str(sorted(candidates)[-1])
    raise RuntimeError("Codex.exe not found")


def find_codex_aumid() -> str:
    command = (
        "$p=Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1;"
        "if($p){Write-Output ($p.PackageFamilyName + '!App')}"
    )
    out = subprocess.check_output(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
        text=True,
        stderr=subprocess.DEVNULL,
        timeout=20,
    ).strip()
    if not out:
        raise RuntimeError("OpenAI.Codex AppUserModelId not found")
    return out


def launch_codex(debug_port: int, extra_env: dict[str, str] | None = None) -> subprocess.Popen[Any]:
    aumid = find_codex_aumid()
    arguments = f"--remote-debugging-port={debug_port} --remote-allow-origins=*"
    activation = r'''
using System;
using System.Runtime.InteropServices;
[ComImport, Guid("2e941141-7f97-4756-ba1d-9decde894a3d"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IApplicationActivationManager { int ActivateApplication(string appUserModelId, string arguments, uint options, out uint processId); int ActivateForFile(string appUserModelId, IntPtr itemArray, string verb, out uint processId); int ActivateForProtocol(string appUserModelId, IntPtr itemArray, out uint processId); }
[ComImport, Guid("45BA127D-10A8-46EA-8AB7-56EA9078943C"), ClassInterface(ClassInterfaceType.None)] class ApplicationActivationManagerClass {}
public static class ProviderPlusAppLauncher { public static uint Launch(string id, string args) { var m=(IApplicationActivationManager)new ApplicationActivationManagerClass(); uint p; int hr=m.ActivateApplication(id,args,0,out p); if(hr<0) Marshal.ThrowExceptionForHR(hr); return p; } }
'''
    script = (
        "Add-Type -TypeDefinition @'\n" + activation + "\n'@; "
        "$p=[ProviderPlusAppLauncher]::Launch(" + json.dumps(aumid) + "," + json.dumps(arguments) + "); "
        "Write-Output $p"
    )
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    result = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        text=True,
        capture_output=True,
        timeout=30,
        env=env,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "AppUserModelId activation failed")
    pid_text = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else "0"
    pid = int(pid_text)
    log(f"launched Codex through AppUserModelId {aumid} (pid={pid}, cdp={debug_port})")
    return SimpleNamespace(pid=pid)  # type: ignore[return-value]


def http_json(url: str, timeout: int = 3) -> Any:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def wait_for_cdp_target(debug_port: int, timeout: int = 45) -> str:
    deadline = time.time() + timeout
    last_error = ""
    while time.time() < deadline:
        try:
            targets = http_json(f"http://127.0.0.1:{debug_port}/json/list", 3)
            if isinstance(targets, list):
                page_targets = [target for target in targets if target.get("webSocketDebuggerUrl") and target.get("type") == "page"]
                preferred = []
                fallback = []
                for target in page_targets:
                    url = str(target.get("url") or "")
                    title = str(target.get("title") or "")
                    lowered = f"{url} {title}".lower()
                    if url.startswith("app://") or "index.html" in lowered:
                        preferred.append(target)
                    elif "codex" in lowered:
                        fallback.append(target)
                    else:
                        fallback.append(target)
                for target in preferred + fallback:
                    return str(target.get("webSocketDebuggerUrl"))
        except Exception as exc:
            last_error = str(exc)
        time.sleep(0.8)
    raise TimeoutError(f"No injectable Codex CDP target found on {debug_port}: {last_error}")


def websocket_handshake(ws_url: str) -> socket.socket:
    parsed = urllib.parse.urlparse(ws_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    sock = socket.create_connection((host, port), timeout=10)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    request = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    ).encode("ascii")
    sock.sendall(request)
    response = b""
    while b"\r\n\r\n" not in response:
        response += sock.recv(4096)
        if len(response) > 65536:
            raise RuntimeError("WebSocket handshake response too large")
    if b" 101 " not in response.split(b"\r\n", 1)[0]:
        raise RuntimeError(f"WebSocket handshake failed: {response[:200]!r}")
    accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()).decode("ascii")
    if accept.encode("ascii") not in response:
        raise RuntimeError("WebSocket accept header mismatch")
    return sock


def ws_send(sock: socket.socket, payload: dict[str, Any]) -> None:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    header = bytearray([0x81])
    length = len(data)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    mask = os.urandom(4)
    header.extend(mask)
    masked = bytes(byte ^ mask[idx % 4] for idx, byte in enumerate(data))
    sock.sendall(bytes(header) + masked)


def ws_recv(sock: socket.socket) -> dict[str, Any]:
    def recv_exact(size: int) -> bytes:
        chunks = b""
        while len(chunks) < size:
            part = sock.recv(size - len(chunks))
            if not part:
                raise RuntimeError("WebSocket closed")
            chunks += part
        return chunks

    first = recv_exact(2)
    opcode = first[0] & 0x0F
    masked = bool(first[1] & 0x80)
    length = first[1] & 0x7F
    if length == 126:
        length = struct.unpack("!H", recv_exact(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", recv_exact(8))[0]
    mask = recv_exact(4) if masked else b""
    data = recv_exact(length)
    if masked:
        data = bytes(byte ^ mask[idx % 4] for idx, byte in enumerate(data))
    if opcode == 0x8:
        raise RuntimeError("WebSocket close frame")
    if opcode == 0x9:
        return {}
    return json.loads(data.decode("utf-8", errors="replace"))


def inject_provider_plus(debug_port: int, admin_port: int) -> bool:
    ws_url = wait_for_cdp_target(debug_port)
    expression = (
        "window.__CODEX_PROVIDER_PLUS_HELPER__="
        + json.dumps(f"http://127.0.0.1:{admin_port}")
        + ";\n"
        + "window.__CODEX_PROVIDER_PLUS_MODEL_CATALOG__="
        + json.dumps(model_catalog(), ensure_ascii=False)
        + ";\n"
        + INJECT_JS.replace("http://127.0.0.1:17856", f"http://127.0.0.1:{admin_port}")
    )
    sock = websocket_handshake(ws_url)
    try:
        ws_send(sock, {"id": 1, "method": "Runtime.enable"})
        ws_send(sock, {"id": 2, "method": "Page.enable"})
        ws_send(sock, {"id": 3, "method": "Page.addScriptToEvaluateOnNewDocument", "params": {"source": expression}})
        ws_send(sock, {"id": 4, "method": "Runtime.evaluate", "params": {"expression": expression, "awaitPromise": True, "returnByValue": True}})
        deadline = time.time() + 20
        ok = False
        while time.time() < deadline:
            message = ws_recv(sock)
            if message.get("id") == 4:
                if "exceptionDetails" in message:
                    raise RuntimeError(json.dumps(message.get("exceptionDetails"), ensure_ascii=False))
                result = message.get("result", {}).get("result", {})
                if result.get("subtype") == "error":
                    raise RuntimeError(json.dumps(result, ensure_ascii=False))
                ok = True
                break
        log("native Codex model-list injection ok" if ok else "native Codex model-list injection timed out")
        return ok
    finally:
        try:
            sock.close()
        except Exception:
            pass


def cdp_evaluate(debug_port: int, expression: str, timeout: int = 20) -> dict[str, Any]:
    ws_url = wait_for_cdp_target(debug_port, timeout)
    sock = websocket_handshake(ws_url)
    try:
        ws_send(sock, {"id": 1, "method": "Runtime.enable"})
        ws_send(sock, {"id": 2, "method": "Runtime.evaluate", "params": {"expression": expression, "awaitPromise": True, "returnByValue": True}})
        deadline = time.time() + timeout
        while time.time() < deadline:
            message = ws_recv(sock)
            if message.get("id") != 2:
                continue
            if "exceptionDetails" in message:
                raise RuntimeError(json.dumps(message["exceptionDetails"], ensure_ascii=False))
            return message.get("result", {}).get("result", {}).get("value", {})
        raise TimeoutError("CDP Runtime.evaluate timed out")
    finally:
        try:
            sock.close()
        except Exception:
            pass


def launch_and_inject_codex(debug_port: int, admin_port: int, stop_existing: bool = False) -> None:
    def worker() -> None:
        try:
            if stop_existing:
                subprocess.run(
                    [
                        "powershell",
                        "-NoProfile",
                        "-ExecutionPolicy",
                        "Bypass",
                        "-Command",
                        "Get-Process -Name 'ChatGPT' -ErrorAction SilentlyContinue | Stop-Process -Force; Start-Sleep -Milliseconds 800",
                    ],
                    text=True,
                    capture_output=True,
                    timeout=20,
                )
            launch_codex(debug_port)
            inject_provider_plus(debug_port, admin_port)
        except Exception as exc:
            log(f"Codex native UI injection failed: {exc}")
    threading.Thread(target=worker, daemon=True).start()


def run_self_test(admin_port: int, relay_port: int) -> int:
    before_config = CONFIG_PATH.read_bytes() if CONFIG_PATH.exists() else b""
    before_auth = AUTH_PATH.read_bytes() if AUTH_PATH.exists() else b""
    before_state = STATE_PATH.read_bytes() if STATE_PATH.exists() else b""
    before_cache = MODELS_CACHE_PATH.read_bytes() if MODELS_CACHE_PATH.exists() else b""
    admin: ThreadingHTTPServer | None = None
    relay: ThreadingHTTPServer | None = None
    failures: list[str] = []
    try:
        admin = serve(admin_port, admin_port, relay_port)
        relay = admin if relay_port == admin_port else serve(relay_port, admin_port, relay_port)
        time.sleep(0.2)
        catalog = http_json(f"http://127.0.0.1:{admin_port}/codex-model-catalog", 5)
        models = catalog.get("models") if isinstance(catalog, dict) else []
        status = http_json(f"http://127.0.0.1:{admin_port}/api/status", 5)
        if catalog.get("native_injection") is not False or status.get("native_injection") is not False:
            failures.append("self-test server unexpectedly reports native injection enabled")
        for required in ("claude-sonnet-4-6", "deepseek-chat", "gemini-2.5-pro", "mimo-v2.5-pro"):
            if required not in models:
                failures.append(f"missing model in catalog: {required}")
        inject_js = urllib.request.urlopen(f"http://127.0.0.1:{admin_port}/inject.js", timeout=5).read().decode("utf-8", errors="replace")
        for marker in ("Response.prototype.json", "/codex-model-catalog", "Codex native model whitelist", "originalFetch", "originalJson.call"):
            if marker not in inject_js:
                failures.append(f"inject script missing marker: {marker}")
        profile = {"model": "claude-sonnet-4-6"}
        chat_req = responses_to_chat_request(
            {
                "model": "unused",
                "input": "hello",
                "stream": False,
                "tools": [{"type": "function", "name": "lookup", "parameters": {"type": "object", "properties": {"q": {"type": "string"}}}}],
            },
            profile,
        )
        if chat_req.get("model") != "claude-sonnet-4-6":
            failures.append("responses_to_chat_request did not preserve profile model")
        if not chat_req.get("tools"):
            failures.append("responses_to_chat_request did not convert tools")
        normalized_claude = normalize_responses_request(
            {"model": "claude-opus-4-8"},
            {"model": "claude-opus-4-8", "input": "hello", "reasoning": {"effort": "high"}},
        )
        if "reasoning" in normalized_claude or "reasoning_effort" in normalized_claude:
            failures.append("normalize_responses_request did not remove incompatible Claude reasoning")
        if normalized_claude.get("model") != "claude-opus-4-8":
            failures.append("normalize_responses_request did not preserve the profile model")
        direct_base, direct_key, direct_relay = codex_route_for_profile(
            {"protocol": "responses", "base_url": "https://example.test/v1", "api_key": "sk-direct"},
            relay_port,
        )
        if direct_base != "https://example.test/v1" or direct_key != "sk-direct" or direct_relay:
            failures.append("Responses profile did not resolve to a direct Codex route")
        chat_base, chat_key, chat_relay = codex_route_for_profile(
            {"protocol": "chat", "base_url": "https://chat.example.test/v1", "api_key": "sk-upstream"},
            relay_port,
        )
        if chat_base != f"http://127.0.0.1:{relay_port}/v1" or chat_key != LOCAL_API_KEY or not chat_relay:
            failures.append("Chat profile did not resolve to the local Responses adapter")
        adjacent_sections = '[model_providers.custom]\nenv_key = "OLD"\n[projects.test]\ntrust_level = "trusted"\n'
        adjacent_sections = set_section_string(adjacent_sections, "model_providers.custom", "env_key", "NEW")
        if 'env_key = "NEW"\n[projects.test]' not in adjacent_sections:
            failures.append("set_section_string joined adjacent TOML sections")
        response = chat_completion_to_response(
            {"id": "chatcmpl_test", "choices": [{"message": {"role": "assistant", "content": "OK"}}]},
            "claude-sonnet-4-6",
        )
        output_types = [item.get("type") for item in response.get("output", [])]
        if output_types != ["message"]:
            failures.append(f"chat_completion_to_response unexpected output types: {output_types}")
        response_with_reasoning = chat_completion_to_response(
            {"choices": [{"message": {"role": "assistant", "content": "<think>R</think>A"}}]},
            "deepseek-reasoner",
        )
        output_types = [item.get("type") for item in response_with_reasoning.get("output", [])]
        if output_types != ["reasoning", "message"]:
            failures.append(f"reasoning conversion unexpected output types: {output_types}")
        after_config = CONFIG_PATH.read_bytes() if CONFIG_PATH.exists() else b""
        after_auth = AUTH_PATH.read_bytes() if AUTH_PATH.exists() else b""
        after_state = STATE_PATH.read_bytes() if STATE_PATH.exists() else b""
        after_cache = MODELS_CACHE_PATH.read_bytes() if MODELS_CACHE_PATH.exists() else b""
        if before_config != after_config:
            failures.append("config.toml changed during self-test")
        if before_auth != after_auth:
            failures.append("auth.json changed during self-test")
        if before_state != after_state:
            failures.append("profiles.json changed during self-test")
        if before_cache != after_cache:
            failures.append("models_cache.json changed during self-test")
        result = {
            "ok": not failures,
            "admin_port": admin_port,
            "relay_port": relay_port,
            "model_count": len(models) if isinstance(models, list) else 0,
            "checked_models": ["claude-sonnet-4-6", "deepseek-chat", "gemini-2.5-pro", "mimo-v2.5-pro"],
            "failures": failures,
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if not failures else 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    finally:
        if admin is not None:
            admin.shutdown()
        if relay is not None and relay is not admin:
            relay.shutdown()


def run_live_inject_test(admin_port: int, relay_port: int, debug_port: int) -> int:
    before_config = CONFIG_PATH.read_bytes() if CONFIG_PATH.exists() else b""
    before_auth = AUTH_PATH.read_bytes() if AUTH_PATH.exists() else b""
    admin: ThreadingHTTPServer | None = None
    relay: ThreadingHTTPServer | None = None
    launched: subprocess.Popen[Any] | None = None
    failures: list[str] = []
    try:
        admin = serve(admin_port, admin_port, relay_port)
        relay = admin if relay_port == admin_port else serve(relay_port, admin_port, relay_port)
        test_home = APP_DIR / "live-test-codex-home"
        test_home.mkdir(parents=True, exist_ok=True)
        launched = launch_codex(debug_port, {"CODEX_HOME": str(test_home)})
        injected = inject_provider_plus(debug_port, admin_port)
        expression = """
(async () => {
  await new Promise((resolve) => setTimeout(resolve, 1200));
  const helper = window.__CODEX_PROVIDER_PLUS_HELPER__ || "";
  const catalog = window.__codexProviderPlusModelCatalog || window.__CODEX_PROVIDER_PLUS_MODEL_CATALOG__ || {};
  const models = Array.isArray(catalog && catalog.models) ? catalog.models : [];
  const options = Array.from(document.querySelectorAll("option")).map((option) => option.value || option.textContent || "");
  return {
    installed: !!window.__codexProviderPlusModelUnlockInstalled,
    helper,
    modelCount: models.length,
    hasClaude: models.includes("claude-sonnet-4-6"),
    hasDeepSeek: models.includes("deepseek-chat"),
    hasGemini: models.includes("gemini-2.5-pro"),
    hasMimo: models.includes("mimo-v2.5-pro"),
    optionHasClaude: options.includes("claude-sonnet-4-6"),
    optionCount: options.length,
    title: document.title,
    url: location.href
  };
})()
"""
        probe = cdp_evaluate(debug_port, expression, 25)
        if not injected:
            failures.append("inject_provider_plus returned false")
        if not probe.get("installed"):
            failures.append("renderer flag was not installed")
        for key, name in (("hasClaude", "claude-sonnet-4-6"), ("hasDeepSeek", "deepseek-chat"), ("hasGemini", "gemini-2.5-pro"), ("hasMimo", "mimo-v2.5-pro")):
            if not probe.get(key):
                failures.append(f"injected renderer catalog missing {name}")
        after_config = CONFIG_PATH.read_bytes() if CONFIG_PATH.exists() else b""
        after_auth = AUTH_PATH.read_bytes() if AUTH_PATH.exists() else b""
        if before_config != after_config:
            failures.append("config.toml changed during live inject test")
        if before_auth != after_auth:
            failures.append("auth.json changed during live inject test")
        result = {
            "ok": not failures,
            "injected": injected,
            "admin_port": admin_port,
            "relay_port": relay_port,
            "debug_port": debug_port,
            "launched_pid": launched.pid if launched is not None else None,
            "probe": probe,
            "note": "optionHasClaude only becomes true when a native select/options node is mounted; installed=true and model catalog checks prove the renderer injection ran.",
            "failures": failures,
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if not failures else 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    finally:
        if admin is not None:
            admin.shutdown()
        if relay is not None and relay is not admin:
            relay.shutdown()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--admin-port", type=int, default=17856)
    parser.add_argument("--relay-port", type=int, default=17857)
    parser.add_argument("--launch-codex", action="store_true")
    parser.add_argument("--debug-port", type=int, default=19229)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--live-inject-test", action="store_true")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--init-only", action="store_true")
    args = parser.parse_args(argv)
    STORE.data["admin_port"] = args.admin_port
    STORE.data["relay_port"] = args.relay_port
    STORE.save()
    model_catalog()
    if args.init_only:
        print(str(STATE_PATH))
        return 0
    if args.self_test:
        return run_self_test(args.admin_port, args.relay_port)
    if args.live_inject_test:
        return run_live_inject_test(args.admin_port, args.relay_port, args.debug_port)
    admin = serve(args.admin_port, args.admin_port, args.relay_port)
    relay = admin if args.relay_port == args.admin_port else serve(args.relay_port, args.admin_port, args.relay_port)
    admin.debug_port = args.debug_port  # type: ignore[attr-defined]
    admin.native_injection = args.launch_codex  # type: ignore[attr-defined]
    if relay is not admin:
        relay.debug_port = args.debug_port  # type: ignore[attr-defined]
        relay.native_injection = args.launch_codex  # type: ignore[attr-defined]
    if args.launch_codex:
        launch_and_inject_codex(args.debug_port, args.admin_port)
    if not args.no_browser:
        try:
            webbrowser.open(f"http://127.0.0.1:{args.admin_port}/")
        except Exception:
            pass
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        admin.shutdown()
        if relay is not admin:
            relay.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
