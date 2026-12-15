#!/usr/bin/env python3
"""JEV yerel yürütücü ajanı: Ollama (/api/chat, yerel model) + küçük araç seti.

Yönetici (Opus) İngilizce iş emri yazar; bu ajan işi yerel modelle (varsayılan qwen3-jev)
yapar ve nihai cevabı TÜRKÇE verir. Claude Code'un ~20K token'lık sistem istemi yerel
donanımda çok yavaş olduğu için kasıtlı olarak küçük bir istem ve 4 araç kullanır.

Çıktı: `--output-format stream-json` verilirse Claude Code uyumlu NDJSON
(assistant/tool_use + result) basar; jrc_director.StreamLineFormatter bunu aynen işler.
Bilinmeyen bayraklar (ör. --verbose, --allowedTools) yok sayılır.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_MODEL = os.environ.get("JRC_OLLAMA_MODEL", "qwen3-jev")
OLLAMA_URL = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
if not OLLAMA_URL.startswith("http"):
    OLLAMA_URL = "http://" + OLLAMA_URL

TOOL_OUT_LIMIT = 6000        # tek araç çıktısı (karakter)
CTX_CHAR_BUDGET = 36000      # ~16K token bağlamda güvenli toplam mesaj karakteri
REQUEST_TIMEOUT_S = 900

SYSTEM_PROMPT = """You are the local executor agent of the JEV workflow, running on the user's Linux machine (home: /home/efe).
A director (Claude Opus) gives you a work order in English. Carry it out yourself with the tools; do not just describe what to do.

Tools: bash (shell command), read_file, write_file, edit_file (exact unique string replace).
Working rules:
- Work in small verified steps. Inspect before you change; after a change, verify it (run, grep, read back).
- Prefer edit_file for small changes; write_file only for new files or full rewrites.
- /home/efe is the user's working folder, not a mess: never delete, move, rename or "clean up" files unless the work order explicitly says so.
- Never touch: /home/efe/Desktop/2TB, ~/.ssh, ~/.gnupg, *.pem, .env files, SQL backups, ~/.claude, ~/.hermes, ~/.openclaw.
- No git in this project. No force pushes, resets, reboots or production deploys unless explicitly ordered.
- Before replacing an existing file, keep a backup copy named <file>.bak-<YYYYMMDD><short-tag> (JEV convention).
- If the work order conflicts with reality, follow reality and say so in your answer.
- Keep tool calls focused; do not dump huge files (use head/grep/offset).

FINAL ANSWER: when the work is done, reply WITHOUT tool calls. The final answer MUST be written in TURKISH:
what you did, which files/records changed, what you verified, and what is missing or failed. Be clear and complete but concise."""

TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": "Run a bash command in the working directory. Returns exit code and combined stdout/stderr (truncated).",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "The bash command to run."},
                    "timeout": {"type": "integer", "description": "Timeout in seconds (default 120, max 600)."},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a text file with line numbers. Use offset/limit for big files.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "offset": {"type": "integer", "description": "First line (1-based). Default 1."},
                    "limit": {"type": "integer", "description": "Max lines. Default 300."},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create or overwrite a file with the given content.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Replace an exact string in a file. old_string must occur exactly once.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_string": {"type": "string"},
                    "new_string": {"type": "string"},
                },
                "required": ["path", "old_string", "new_string"],
            },
        },
    },
]

# ---------------------------------------------------------------- güvenlik

_FORBIDDEN_PATH_RE = re.compile(
    r"(/Desktop/2TB|(^|[\s/~'\"])\.ssh(/|\b)|(^|[\s/~'\"])\.gnupg(/|\b)|\.pem\b|(^|[\s/'\"])\.env\b|"
    r"/\.claude(/|\b)|/\.hermes(/|\b)|/\.openclaw(/|\b)|~/\.claude|~/\.hermes|~/\.openclaw)"
)
_DANGEROUS_CMD_RE = re.compile(
    r"(\brm\s+-[a-zA-Z]*[rf][a-zA-Z]*\s+(/|~|/home/efe|\$HOME)(\s|/?$|/\*)|\bmkfs\b|\bdd\s+[^|]*of=/dev/|"
    r"\b(shutdown|reboot|poweroff|halt)\b|\bgit\s+push\s+[^|]*(-f\b|--force)|\bgit\s+reset\s+--hard|"
    r":\(\)\s*\{|\bchmod\s+-R\s+777\s+/|\bsudo\b)"
)


def _guard(text: str) -> str | None:
    if _FORBIDDEN_PATH_RE.search(text or ""):
        return "BLOCKED: this path is forbidden in JEV (2TB, .ssh, .gnupg, .pem, .env, .claude, .hermes, .openclaw)."
    if _DANGEROUS_CMD_RE.search(text or ""):
        return "BLOCKED: destructive/privileged command is not allowed for the local executor (rm -rf on home/root, mkfs, dd, sudo, reboot, force push, hard reset)."
    return None


def _clip(text: str, limit: int = TOOL_OUT_LIMIT) -> str:
    if len(text) <= limit:
        return text
    head = limit * 2 // 3
    return text[:head] + f"\n…[{len(text) - limit} chars truncated]…\n" + text[-(limit - head):]


def _resolve(path: str, cwd: Path) -> Path:
    p = Path(os.path.expanduser(str(path or "").strip()))
    return p if p.is_absolute() else (cwd / p)


# ---------------------------------------------------------------- araçlar

def tool_bash(args: dict[str, Any], cwd: Path) -> str:
    cmd = str(args.get("command") or "").strip()
    if not cmd:
        return "ERROR: empty command"
    blocked = _guard(cmd)
    if blocked:
        return blocked
    try:
        to = max(1, min(int(args.get("timeout") or 120), 600))
    except (TypeError, ValueError):
        to = 120
    try:
        proc = subprocess.run(
            ["bash", "-lc", cmd], cwd=str(cwd), capture_output=True, text=True,
            errors="replace", timeout=to, stdin=subprocess.DEVNULL,
            env={**os.environ, "JEV_ORIGIN": "1"},
        )
        out = (proc.stdout or "") + (("\n[stderr]\n" + proc.stderr) if proc.stderr.strip() else "")
        return f"exit_code={proc.returncode}\n{_clip(out.strip()) or '(no output)'}"
    except subprocess.TimeoutExpired as exc:
        partial = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        return f"ERROR: timed out after {to}s\n{_clip(partial)}"


def tool_read_file(args: dict[str, Any], cwd: Path) -> str:
    raw = str(args.get("path") or "")
    if _guard(raw):
        return _guard(raw) or ""
    p = _resolve(raw, cwd)
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except IsADirectoryError:
        return "ERROR: path is a directory; use bash ls."
    except OSError as exc:
        return f"ERROR: {exc}"
    try:
        off = max(1, int(args.get("offset") or 1))
        lim = max(1, min(int(args.get("limit") or 300), 1000))
    except (TypeError, ValueError):
        off, lim = 1, 300
    chunk = lines[off - 1: off - 1 + lim]
    body = "\n".join(f"{i}\t{ln}" for i, ln in enumerate(chunk, start=off))
    more = f"\n…({len(lines)} lines total; continue with offset={off + lim})" if off - 1 + lim < len(lines) else ""
    return _clip(body, 12000) + more if body else f"(empty or offset beyond end; {len(lines)} lines)"


def tool_write_file(args: dict[str, Any], cwd: Path) -> str:
    raw = str(args.get("path") or "")
    if _guard(raw):
        return _guard(raw) or ""
    p = _resolve(raw, cwd)
    content = str(args.get("content") if args.get("content") is not None else "")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    except OSError as exc:
        return f"ERROR: {exc}"
    return f"OK: wrote {len(content)} chars to {p}"


def tool_edit_file(args: dict[str, Any], cwd: Path) -> str:
    raw = str(args.get("path") or "")
    if _guard(raw):
        return _guard(raw) or ""
    p = _resolve(raw, cwd)
    old = str(args.get("old_string") or "")
    new = str(args.get("new_string") if args.get("new_string") is not None else "")
    if not old:
        return "ERROR: old_string is empty"
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as exc:
        return f"ERROR: {exc}"
    n = text.count(old)
    if n != 1:
        return f"ERROR: old_string found {n} times (must be exactly 1). Read the file and use a longer unique snippet."
    try:
        p.write_text(text.replace(old, new, 1), encoding="utf-8")
    except OSError as exc:
        return f"ERROR: {exc}"
    return f"OK: edited {p}"


TOOL_IMPL = {"bash": tool_bash, "read_file": tool_read_file, "write_file": tool_write_file, "edit_file": tool_edit_file}
# StreamLineFormatter / format_tool_call Claude araç adlarını tanır
CLAUDE_NAME = {"bash": "Bash", "read_file": "Read", "write_file": "Write", "edit_file": "Edit"}


def _claude_input(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name in ("read_file", "write_file", "edit_file"):
        d = {"file_path": args.get("path")}
        if name == "read_file":
            d.update({k: args[k] for k in ("offset", "limit") if k in args})
        return d
    return dict(args)


# ---------------------------------------------------------------- çıktı

class Emitter:
    def __init__(self, stream_json: bool, model: str) -> None:
        self.stream_json = stream_json
        self.model = model

    def _j(self, obj: dict[str, Any]) -> None:
        print(json.dumps(obj, ensure_ascii=False), flush=True)

    def init(self, session: str, cwd: Path) -> None:
        if self.stream_json:
            self._j({"type": "system", "subtype": "init", "session_id": session, "model": self.model, "cwd": str(cwd)})

    def assistant(self, text: str, calls: list[tuple[str, dict[str, Any]]]) -> None:
        if self.stream_json:
            content: list[dict[str, Any]] = []
            if text.strip():
                content.append({"type": "text", "text": text.strip()})
            for i, (name, args) in enumerate(calls):
                content.append({"type": "tool_use", "id": f"t{time.time_ns()}_{i}",
                                "name": CLAUDE_NAME.get(name, name), "input": _claude_input(name, args)})
            if content:
                self._j({"type": "assistant", "message": {"role": "assistant", "model": self.model, "content": content}})
            return
        if text.strip():
            print(f"💬 {' '.join(text.split())[:200]}", flush=True)
        for name, args in calls:
            summary = args.get("command") or args.get("path") or ""
            print(f"▸ {CLAUDE_NAME.get(name, name)}: {' '.join(str(summary).split())[:160]}", flush=True)

    def result(self, text: str, is_error: bool, turns: int, started: float, usage: dict[str, int]) -> None:
        if self.stream_json:
            self._j({"type": "result", "subtype": "error" if is_error else "success", "is_error": is_error,
                     "result": re.sub(r"^\s*(Final Answer|Nihai Cevap|Sonuç)\s*:\s*", "", text, flags=re.I), "num_turns": turns, "duration_ms": int((time.time() - started) * 1000),
                     "usage": usage, "model": self.model})
            return
        print(("\n" if turns else "") + text, flush=True)


# ---------------------------------------------------------------- model döngüsü

_THINK_RE = re.compile(r"<think>.*?</think>", re.S)
_TOOLCALL_TXT_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S)


def _chat(model: str, messages: list[dict[str, Any]], think: bool) -> dict[str, Any]:
    body = json.dumps({"model": model, "messages": messages, "tools": TOOLS, "stream": False,
                       "think": think, "keep_alive": "24h"}).encode()
    req = urllib.request.Request(f"{OLLAMA_URL}/api/chat", data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _extract_calls(msg: dict[str, Any]) -> tuple[str, list[tuple[str, dict[str, Any]]]]:
    text = _THINK_RE.sub("", str(msg.get("content") or "")).strip()
    calls: list[tuple[str, dict[str, Any]]] = []
    for tc in msg.get("tool_calls") or []:
        fn = (tc or {}).get("function") or {}
        args = fn.get("arguments") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {"command": args} if fn.get("name") == "bash" else {}
        calls.append((str(fn.get("name") or ""), args if isinstance(args, dict) else {}))
    if not calls:  # bazı yerel modeller çağrıyı metin içinde verir
        for m in _TOOLCALL_TXT_RE.finditer(text):
            try:
                obj = json.loads(m.group(1))
            except ValueError:
                continue
            args = obj.get("arguments") or obj.get("parameters") or {}
            calls.append((str(obj.get("name") or ""), args if isinstance(args, dict) else {}))
        if calls:
            text = _TOOLCALL_TXT_RE.sub("", text).strip()
    return text, calls


def _shrink_history(messages: list[dict[str, Any]]) -> None:
    """Bağlam bütçesi aşılırsa eski araç çıktılarını kısaltır (sistem + ilk görev korunur)."""
    def total() -> int:
        return sum(len(str(m.get("content") or "")) for m in messages)
    i = 2
    while total() > CTX_CHAR_BUDGET and i < len(messages) - 4:
        m = messages[i]
        c = str(m.get("content") or "")
        if m.get("role") == "tool" and len(c) > 400:
            m["content"] = c[:300] + "\n…[old output trimmed]"
        i += 1


def run(task: str, model: str, effort: str, extra_system: str, cwd: Path, max_steps: int, stream_json: bool) -> int:
    em = Emitter(stream_json, model)
    started = time.time()
    session = f"ollama-{int(started)}-{os.getpid()}"
    em.init(session, cwd)
    think = effort in ("high", "xhigh", "max")
    sys_txt = SYSTEM_PROMPT + f"\nWorking directory: {cwd}\nDate: {time.strftime('%Y-%m-%d %H:%M')}"
    if extra_system.strip():
        sys_txt += "\n\n[Additional instructions]\n" + extra_system.strip()
    messages: list[dict[str, Any]] = [{"role": "system", "content": sys_txt}, {"role": "user", "content": task}]
    usage = {"input_tokens": 0, "output_tokens": 0}
    last_text = ""
    nudged = False
    for step in range(1, max_steps + 1):
        _shrink_history(messages)
        try:
            resp = _chat(model, messages, think)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            em.result(f"Yerel model (Ollama {model}) hatası: {exc}", True, step - 1, started, usage)
            return 1
        if resp.get("error"):
            em.result(f"Yerel model (Ollama {model}) hatası: {resp.get('error')}", True, step - 1, started, usage)
            return 1
        usage["input_tokens"] += int(resp.get("prompt_eval_count") or 0)
        usage["output_tokens"] += int(resp.get("eval_count") or 0)
        msg = resp.get("message") or {}
        text, calls = _extract_calls(msg)
        if text:
            last_text = text
        if not calls:
            if not text and not nudged:
                nudged = True
                messages.append({"role": "user", "content": "Write your final answer now, in Turkish."})
                continue
            em.result(text or "İş bitti ancak yerel model bir özet yazmadı.", False, step, started, usage)
            return 0
        em.assistant(text, calls)
        messages.append({"role": "assistant", "content": text,
                         "tool_calls": [{"function": {"name": n, "arguments": a}} for n, a in calls]})
        for name, args in calls:
            impl = TOOL_IMPL.get(name)
            out = impl(args, cwd) if impl else f"ERROR: unknown tool '{name}'. Use bash, read_file, write_file or edit_file."
            messages.append({"role": "tool", "tool_name": name, "content": out})
    em.result(
        (last_text + "\n\n" if last_text else "")
        + f"⚠️ Yerel yürütücü {max_steps} adım sınırına ulaştı; iş tamamlanmamış olabilir.",
        True, max_steps, started, usage,
    )
    return 2


def main() -> int:
    ap = argparse.ArgumentParser(description="JEV yerel Ollama yürütücü ajanı")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--effort", default="low")
    ap.add_argument("--system", default="", help="Sistem istemine eklenecek metin (yönetici iş emri vb.)")
    ap.add_argument("--prompt", default=None, help="Görev metni")
    ap.add_argument("--cwd", default=None)
    ap.add_argument("--max-steps", type=int, default=int(os.environ.get("JRC_OLLAMA_MAX_STEPS", "40")))
    ap.add_argument("--output-format", default="text")
    ap.add_argument("-p", "--print", dest="print_mode", action="store_true")
    args, rest = ap.parse_known_args()
    task = args.prompt
    if task is None:
        positional = [r for r in rest if not r.startswith("-")]
        task = positional[-1] if positional else ""
    if not task.strip():
        print("görev metni yok (--prompt)", file=sys.stderr)
        return 2
    cwd = Path(args.cwd).expanduser().resolve() if args.cwd else Path.cwd()
    return run(task, args.model, args.effort.lower(), args.system, cwd, max(1, args.max_steps),
               args.output_format == "stream-json")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("error: interrupted", flush=True)
        sys.exit(130)
