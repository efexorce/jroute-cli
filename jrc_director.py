"""JRC Yönetici Katmanı (jrc_director) — işin NASIL yapılacağını Opus yönetir.

Akış (jrc / jroute insan görevleri):
    1. jrc motoru + modeli + eforu seçer (router.analyze_task_with_jev) — değişmedi.
    2. Opus salt-okunur araçlarla projeye bakıp yürütücü için bir "iş emri" yazar.
    3. Seçilen yürütücü (claude/agy) iş emriyle çalışır; `.jrc_context.md`'ye YAZMAZ,
       bitince kısa raporunu ~/.cache/jroute/reports/ altına bırakır.
    4. Opus raporu + değişen dosyaları denetler ve `.jrc_context.md` içindeki
       'Ortak Notlar' satırını yazar.

Yürütücü zaten yönetici modelse (Opus) ek çağrı yapılmaz: hem yönetir hem notu kendi yazar.
Yöneticiye ulaşılamazsa (kota, zaman aşımı) görev eski yönetimsiz akışla çalışır.

Token tasarrufu (oturum yönetimi):
  - İş emri ve not aynı yönetici oturumunda yürür: not adımı `--resume` ile iş emri
    oturumuna devam eder; görev/iş emri/proje okuması yeniden gönderilmez, önbellekten gelir.
    Oturum görev başına açılır ve görev bitince bırakılır (sınırsız büyüyen geçmiş yok).
  - Basit görevlerde (efor low veya haiku/flash rotası) yönetici hiç çağrılmaz;
    yürütücü notu kendi yazar (skip_trivial).

Hız (prefetch): iş emri jrc kararını BEKLEMEZ; görev gelince start_prefetch() ile karar analiziyle
  paralel başlar. Karar yöneticiyi gerektirmezse resolve_prefetch() süreci öldürür.

Ayar: jrc_policy.json → "director": {"enabled", "model", "effort", "timeout_s",
      "skip_trivial", "reuse_session", "prefetch"}
      (`jrc director on|off`). Yalnızca standart kütüphane kullanır.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import jrc_context  # noqa: E402
import jrc_gate  # noqa: E402
from jrc_profiles import EFFORT_ORDER, ROUTE_PROFILES, agy_model_for, agy_supports_effort  # noqa: E402

DEFAULTS: dict[str, Any] = {
    "enabled": False, "model": "argon", "effort": "medium", "timeout_s": 300,
    "job_timeout_s": 1500, "skip_trivial": True, "reuse_session": True, "prefetch": True,
}
TRIVIAL_ROUTES = {"claude_haiku", "agy_flash"}
CACHE_DIR = Path.home() / ".cache" / "jroute"
REPORT_DIR = CACHE_DIR / "reports"
QUOTA_STATE_FILE = CACHE_DIR / "director_quota.json"
AGY_QUOTA_CACHE_FILE = CACHE_DIR / "agy_quota_cache.json"
CLAUDE_QUOTA_CACHE_FILE = CACHE_DIR / "claude_quota_cache.json"
AGY_BRAIN_DIR = Path.home() / ".gemini" / "antigravity-cli" / "brain"
PLAN_LIMIT = 6000  # agy -p argüman sınırı (131KB) ve yürütücü bağlamı için
NO_NOTE = "YOK"

_AGY_QUOTA_RE = re.compile(r"RESOURCE_EXHAUSTED|Individual quota reached|quota.*exceeded|rate[ _-]?limit|\b429\b", re.I)
_CLAUDE_QUOTA_RE = re.compile(r"(?:You['\u2019]ve )?hit your [^\n·]*limit", re.I)
_AGY_RESET_RE = re.compile(r"Resets in ((?:\d+h)?(?:\d+m)?(?:\d+s)?)", re.I)

_SESSION_LOCK = threading.Lock()
_SESSION_MAP: dict[str, str] = {}
_AGY_CONV_IDS: set[str] = set()


def _map_agy_session(key: str | None, conv_id: str) -> None:
    if not conv_id:
        return
    with _SESSION_LOCK:
        _AGY_CONV_IDS.add(conv_id)
        if key:
            _SESSION_MAP[key] = conv_id
        _SESSION_MAP[conv_id] = conv_id


def _resolve_session_id(session: str | None) -> str | None:
    if not session:
        return None
    with _SESSION_LOCK:
        return _SESSION_MAP.get(session, session)


def _can_resume_agy(session: str | None) -> str | None:
    real = _resolve_session_id(session)
    if not real:
        return None
    with _SESSION_LOCK:
        known = real in _AGY_CONV_IDS
    if known or (AGY_BRAIN_DIR / real).exists():
        return real
    return None


def _dur_seconds(txt: str) -> int:
    total = 0
    for val, unit in re.findall(r"(\d+)([hms])", txt.lower()):
        total += int(val) * {"h": 3600, "m": 60, "s": 1}[unit]
    return total


def _parse_iso_ts(iso_str: str | None) -> float:
    if not iso_str:
        return 0.0
    try:
        return dt.datetime.fromisoformat(str(iso_str).replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _load_quota_state() -> dict[str, float]:
    try:
        raw = json.loads(QUOTA_STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {
                "agy_reset_at": float(raw.get("agy_reset_at") or 0.0),
                "claude_reset_at": float(raw.get("claude_reset_at") or 0.0),
            }
    except Exception:
        pass
    return {"agy_reset_at": 0.0, "claude_reset_at": 0.0}


def _mark_quota_exhausted(tool: str, err_msg: str) -> None:
    now_ts = time.time()
    reset_at = now_ts + 1800.0
    if tool == "agy":
        m = _AGY_RESET_RE.search(err_msg or "")
        if m and m.group(1):
            d = _dur_seconds(m.group(1))
            if d > 0:
                reset_at = now_ts + d
    state = _load_quota_state()
    key = "agy_reset_at" if tool == "agy" else "claude_reset_at"
    state[key] = max(state.get(key, 0.0), reset_at)
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        QUOTA_STATE_FILE.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    except Exception:
        pass


def _is_tool_quota_full(tool: str) -> bool:
    now_ts = time.time()
    state = _load_quota_state()
    if tool == "agy":
        if state.get("agy_reset_at", 0.0) > now_ts:
            return True
        if AGY_QUOTA_CACHE_FILE.is_file():
            try:
                cached = json.loads(AGY_QUOTA_CACHE_FILE.read_text(encoding="utf-8"))
                groups = (cached.get("response") or {}).get("groups") or []
                for grp in groups:
                    if "gemini" not in str(grp.get("displayName") or "").lower():
                        continue
                    for b in grp.get("buckets") or []:
                        rem = float(b.get("remainingFraction", 1.0))
                        rst = _parse_iso_ts(b.get("resetTime"))
                        if rem <= 0.0 and rst > now_ts:
                            return True
            except Exception:
                pass
        return False

    if tool == "claude":
        if state.get("claude_reset_at", 0.0) > now_ts:
            return True
        if CLAUDE_QUOTA_CACHE_FILE.is_file():
            try:
                cached = json.loads(CLAUDE_QUOTA_CACHE_FILE.read_text(encoding="utf-8"))
                resp = cached.get("response") or {}
                for k in ("five_hour", "seven_day", "seven_day_opus"):
                    b = resp.get(k)
                    if isinstance(b, dict) and float(b.get("utilization") or 0.0) >= 100.0:
                        rst = _parse_iso_ts(b.get("resets_at"))
                        if rst > now_ts:
                            return True
            except Exception:
                pass
        return False
    return False


def config() -> dict[str, Any]:
    cfg = dict(DEFAULTS)
    user = jrc_gate.load_policy().get("director")
    if isinstance(user, dict):
        cfg.update(user)
    return cfg


def set_enabled(enabled: bool) -> None:
    """Politika dosyasında yöneticiyi açar/kapatır (dosya yerinde yazılır, inode korunur)."""
    pf = jrc_gate._policy_file()
    try:
        user = json.loads(pf.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        user = {}
    user.setdefault("director", {})["enabled"] = bool(enabled)
    pf.write_text(json.dumps(user, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def set_model(model: str, effort: str | None = None) -> dict[str, Any]:
    """Politika dosyasında yönetici modelini günceller (dosya yerinde yazılır, inode korunur)."""
    pf = jrc_gate._policy_file()
    try:
        user = json.loads(pf.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        user = {}
    d = user.setdefault("director", {})
    d["model"] = str(model).strip()
    if effort:
        d["effort"] = str(effort).strip()
    pf.write_text(json.dumps(user, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return config()


def _spec_for_model(raw_model: str, effort: str) -> tuple[str, str, str, str]:
    """(tool, cli_model, effort, display_name) döndürür."""
    m = (raw_model or "argon").strip().lower()
    eff = (effort or "medium").strip().lower()
    if m in ("argon", "agy_argon") or m.startswith("gemini-4-argon"):
        return "agy", agy_model_for("gemini-4-argon-medium", eff), eff, "Argon"
    if m in ("carbon", "agy_carbon") or m.startswith("gemini-4-carbon"):
        return "agy", agy_model_for("gemini-4-carbon-medium", eff), eff, "Carbon"
    if m in ("hydrogen", "agy_hydrogen") or m.startswith("gemini-4-hydrogen"):
        return "agy", agy_model_for("gemini-4-hydrogen-high", eff), eff, "Hydrogen"
    if m in ("flash", "agy_flash") or m.startswith("gemini-3.8-flash"):
        return "agy", agy_model_for("gemini-3.8-flash-medium", eff), eff, "Flash"
    if m.startswith("gemini-") or m.startswith("agy"):
        clean = m.replace("gemini-4-", "").replace("gemini-3.8-", "").replace("agy_", "").replace("agy-", "")
        return "agy", agy_model_for(m, eff), eff, (clean.split("-")[0].capitalize() or "Argon")
    clean_c = m.replace("claude-", "").replace("claude_", "")
    return "claude", str(raw_model or "opus").strip(), eff, (clean_c.split("-")[0].capitalize() or "Opus")


def _resolve_director(cfg: dict[str, Any] | None = None) -> tuple[str, str, str, str]:
    """Aktif yönetici (tool, cli_model, effort, display_name): Opus/Claude → claude, Argon/Gemini → agy."""
    c = cfg if cfg is not None else config()
    raw_model = str(c.get("model", "argon")).strip()
    tool, cli_model, effort, name = _spec_for_model(raw_model, str(c.get("effort", "medium")))
    return tool, cli_model, effort, name


def _fast_mode_effort(fallback: str = "low") -> str:
    """fast_mode True → 'low', False → 'high'; hata durumunda yedek efor."""
    try:
        return "low" if jrc_gate.fast_mode() else "high"
    except Exception:
        return fallback if fallback in EFFORT_ORDER else "low"


def fixed_executor(cfg: dict[str, Any] | None = None) -> tuple[str, str] | None:
    """Politikadaki sabit yürütücü: jrc_policy.json → director.executor {"route", "effort"}.

    Varsa (route, effort) döner; yoksa None (yürütücü ailesi yöneticiye bağlı, eski davranış).
    Efor fast_mode bayrağına bağlıdır: fast_mode True → 'low', False → 'high'.
    Politikadaki executor.effort yalnızca yedek değer olarak kullanılır.
    """
    c = cfg if cfg is not None else config()
    ex = c.get("executor")
    if not isinstance(ex, dict):
        return None
    route = str(ex.get("route") or "").strip().lower()
    if route not in ROUTE_PROFILES:
        return None
    fallback_eff = str(ex.get("effort") or "").strip().lower()
    if fallback_eff not in EFFORT_ORDER:
        fallback_eff = ROUTE_PROFILES[route]["default_effort"]
    eff = _fast_mode_effort(fallback_eff)
    return route, eff


def executor_tool() -> str:
    """Yürütücü ailesi: sabit yürütücü varsa onun aracı ('agy'); yoksa yöneticiye göre
    (Opus/Claude → 'claude', Argon/Gemini → 'agy')."""
    fx = fixed_executor()
    if fx:
        return ROUTE_PROFILES[fx[0]]["tool"]
    return _resolve_director()[0]


def _fixed_executor_name(route: str) -> str:
    return route.split("_", 1)[-1].capitalize()


def _rota_options(tool: str | None = None) -> list[str]:
    fx = fixed_executor()
    if fx and (tool is None or ROUTE_PROFILES[fx[0]]["tool"] == tool):
        return [fx[0]]
    tool = tool or executor_tool()
    return [k for k, v in ROUTE_PROFILES.items() if v["tool"] == tool]


def _rota_tag_line(tool: str | None = None) -> str:
    return f"[ROTA: {'|'.join(_rota_options(tool))} | EFOR: {'|'.join(EFFORT_ORDER)}]"


_ROTA_CRITERIA: dict[str, str] = {
    "agy_flash": "Hızlı sorgu, durum/log kontrolü, basit tek satırlık değişiklik veya hafif komutlar.",
    "agy_argon": "Tam kapsamlı web geliştirme, UI/frontend, API/webhook, botlar (Telegram/WhatsApp), servis/deploy veya çok adımlı işler.",
    "agy_carbon": "Dengeli yüksek kaliteli akıl yürütme, görsel ürün/fotoğraf düzenleme, yapılandırılmış mühendislik görevleri.",
    "agy_neon": "Yönetici iş emrini uygulayan hızlı ve ucuz yürütücü: somut, sınırları belli düzenleme/sorgu/adım adım işler.",
    "agy_hydrogen": "Derin araştırma, çoklu ajan orkestrasyonu, karmaşık algoritma/mimari tasarım veya en yüksek muhakeme gerektiren sistem incelemeleri.",
    "claude_haiku": "Hızlı sorgu, durum/log kontrolü, küçük script/biçim düzeltmesi, README veya tek dosyalık hafif değişiklik.",
    "claude_sonnet": "Standart yazılım işleri: hata düzeltme, özellik ekleme, web/UI/API/bot geliştirme, refactor, test yazma, çok adımlı işler.",
    "claude_opus": "Karmaşık çok dosyalı değişiklik, kritik prod hatası, veritabanı/ORM (Odoo, PostgreSQL) mimarisi, yüksek riskli backend, derin araştırma.",
    "claude_fable": "Amiral gemisi yaratıcı 3D/WebGL, karmaşık oyun/animasyon sistemleri veya Fable açıkça istendiğinde.",
}


def _fixed_executor_hint(route: str) -> str:
    """Sabit yürütücünün kabiliyet notu (yöneticinin iş emrini ona göre yazması için)."""
    if ROUTE_PROFILES.get(route, {}).get("tool") == "ollama":
        return (
            "Yürütücü bu makinede çalışan KÜÇÜK yerel bir model (Ollama · Qwen3 8B, ~16K bağlam, yavaş). "
            "Araçları yalnızca: bash, read_file, write_file, edit_file (tam ve tekil metin değiştirme). "
            "Bu yüzden iş emrini çok somut yaz: tam dosya yolları, çalıştırılacak komutlar, değiştirilecek fonksiyon/satır, "
            "doğrulama komutu. Çok dosyalı büyük refaktör, uzun dosyaların tamamını okuma ya da web tarayıcı işi verme; "
            "gerekiyorsa işi küçük adımlara böl."
        )
    return ""


def _rota_criteria_text(tool: str | None = None) -> str:
    return "\n".join(f"- `{k}`: {_ROTA_CRITERIA.get(k, ROUTE_PROFILES[k]['criteria'])}" for k in _rota_options(tool))


def director_name() -> str:
    """'argon' → 'Argon', 'opus' → 'Opus' (ekran ve istem metinleri için)."""
    return _resolve_director()[3]


def director_label() -> str:
    """Arayüz etiketi: sabit yürütücü varsa 'Opus → agy Neon (low)', yoksa yönetici adı."""
    fx = fixed_executor()
    if not fx:
        return director_name()
    return f"{director_name()} → {ROUTE_PROFILES[fx[0]]['tool']} {_fixed_executor_name(fx[0])} ({fx[1]})"


def _is_trivial(decision: dict[str, Any]) -> bool:
    # Sabit yürütücüde (ör. Neon/low) efor her zaman low'dur; bu yüzden yönetici atlanmasın.
    # Basitlik yalnızca jev kararına bakar: karar zaten sabit rotaysa efor/rota ölçüt sayılmaz.
    fx = fixed_executor()
    if fx and decision.get("route_key") == fx[0]:
        return False
    return decision.get("effort") == "low" or decision.get("route_key") in TRIVIAL_ROUTES


def _is_director_model(model: str, cfg: dict[str, Any]) -> bool:
    _, cli_model, _, name = _resolve_director(cfg)
    m_low = str(model).lower()
    return cli_model.lower() in m_low or name.lower() in m_low


def active_for(decision: dict[str, Any]) -> bool:
    """Bu karar için ayrı bir yönetici adımı gerekli mi?"""
    cfg = config()
    if not cfg.get("enabled"):
        return False
    # Basit görevde yönetici çağrısı işin kendisinden pahalı olur.
    if cfg.get("skip_trivial", True) and _is_trivial(decision):
        return False
    if fixed_executor(cfg):
        return True  # yürütücü sabit (Neon): yönetici modeli yürütücü olmadığından iş emri her zaman yazılır
    tool, _, _, _ = _resolve_director(cfg)
    # Yönetici Claude (Opus) ve yürütücü de aynı Claude modeliyse ek çağrı yapılmaz (notu kendi yazar).
    # Yönetici Argon (agy) iken ayrı yönetici iş emri ve ortak hafıza notu denetimi her zaman çalışır.
    return not (tool == "claude" and decision.get("tool") == "claude" and _is_director_model(decision.get("model", ""), cfg))


def _parse_agy_json_output(stdout: str, stderr: str, rc: int) -> tuple[str, str]:
    """`agy --output-format json` çıktısından (response_text, conversation_id) ayıklar."""
    conv_id = ""
    obj: dict[str, Any] | None = None
    for raw_line in reversed((stdout or "").splitlines()):
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            cand = json.loads(line)
            if isinstance(cand, dict):
                obj = cand
                break
        except ValueError:
            continue
    if obj is not None:
        conv_id = str(obj.get("conversation_id") or obj.get("session_id") or "").strip()
        status = str(obj.get("status") or "").upper()
        if status == "ERROR":
            err_txt = str(obj.get("error") or stderr or stdout or f"agy çıkış kodu {rc}").strip()
            raise RuntimeError(err_txt[:300])
        resp = str(obj.get("response") or "").strip()
        if resp:
            return resp, conv_id
    out = (stdout or "").strip()
    if rc != 0 or not out:
        raise RuntimeError((stderr or out or f"agy çıkış kodu {rc}").strip()[:300])
    return out, conv_id


def _ask_director_once(
    tool: str,
    cli_model: str,
    effort: str,
    timeout_s: float,
    prompt: str,
    cwd: Path,
    task: str,
    session: str | None = None,
    resume: bool = False,
    on_start: Callable[[subprocess.Popen], None] | None = None,
) -> str:
    t0 = time.perf_counter()
    if tool == "agy":
        cmd = [
            "agy",
            "--mode", "plan",
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
            "--model", cli_model,
            *(["--effort", effort] if agy_supports_effort(cli_model) else []),
            "--output-format", "json",
        ]
        if session and resume:
            real_conv = _can_resume_agy(session)
            if not real_conv:
                raise RuntimeError("devam edilecek agy yönetici oturumu bulunamadı")
            cmd += ["--conversation", real_conv]
        cmd += ["-p", prompt]
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            cwd=str(cwd), env={**os.environ, "JEV_ORIGIN": "1"},
        )
        if on_start:
            on_start(proc)
        try:
            stdout, stderr = proc.communicate(None, timeout=timeout_s)
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        out, conv_id = _parse_agy_json_output(stdout or "", stderr or "", proc.returncode)
        if conv_id:
            _map_agy_session(session, conv_id)
    else:
        cmd = [
            "claude", "--model", cli_model, "--effort", effort,
            "-p", "--tools", "Read,Grep,Glob", "--strict-mcp-config",
        ]
        if session:
            cmd += ["--resume", session] if resume else ["--session-id", session]
        else:
            cmd.append("--no-session-persistence")
        proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            cwd=str(cwd), env={**os.environ, "JEV_ORIGIN": "1"},
        )
        if on_start:
            on_start(proc)
        try:
            stdout, stderr = proc.communicate(prompt, timeout=timeout_s)
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        out = (stdout or "").strip()
        if proc.returncode != 0 or not out:
            raise RuntimeError((stderr or out or f"claude çıkış kodu {proc.returncode}").strip()[:300])

    try:
        jrc_gate.record(
            "director",
            {"tool": tool, "model": cli_model, "effort": effort,
             "latency_ms": round((time.perf_counter() - t0) * 1000, 1)},
            task,
        )
    except Exception:
        pass
    return out


def _ask_director(prompt: str, cwd: Path, task: str, session: str | None = None, resume: bool = False,
                  on_start: Callable[[subprocess.Popen], None] | None = None) -> str:
    """Yönetici modeli (Argon/agy) salt-okunur araçlarla tek seferlik çalıştırır; yanıt metnini döndürür."""
    cfg = config()
    timeout_s = float(cfg.get("timeout_s", 300))
    tool, cli_model, effort, _ = _resolve_director(cfg)
    try:
        return _ask_director_once(
            tool, cli_model, effort, timeout_s, prompt, cwd, task,
            session=session, resume=resume, on_start=on_start,
        )
    except KeyboardInterrupt:
        raise
    except Exception as exc:
        err_str = str(exc)
        is_quota = (_AGY_QUOTA_RE.search(err_str) if tool == "agy" else _CLAUDE_QUOTA_RE.search(err_str)) is not None
        if is_quota and not resume:
            _mark_quota_exhausted(tool, err_str)
        raise


def _executor_line(decision: dict[str, Any] | None) -> str:
    fx = fixed_executor()
    if fx:
        return f"{ROUTE_PROFILES[fx[0]]['tool']} · {_fixed_executor_name(fx[0])} · efor {fx[1]}"
    if not decision:
        return f"{executor_tool()} (alt modeli ve eforu ilk satırda [ROTA: ... | EFOR: ...] ile sen seçeceksin)"
    return f"{decision.get('tool')} · {decision.get('model')} · efor {decision.get('effort')}"


_ROTA_TAG_RE = re.compile(
    r"^\s*\[?\s*ROTA\s*:\s*([a-zA-Z0-9_.-]+)\s*\|\s*EFOR\s*:\s*([a-zA-Z0-9_.-]+)\s*\]?\s*$",
    re.I | re.M,
)

_ROTA_ALIASES: dict[str, str] = {
    "agy_flash": "agy_flash",
    "flash": "agy_flash",
    "gemini-3.8-flash": "agy_flash",
    "agy_argon": "agy_argon",
    "argon": "agy_argon",
    "gemini-4-argon": "agy_argon",
    "agy_carbon": "agy_carbon",
    "carbon": "agy_carbon",
    "gemini-4-carbon": "agy_carbon",
    "agy_neon": "agy_neon",
    "neon": "agy_neon",
    "gemini-4-neon": "agy_neon",
    "agy_hydrogen": "agy_hydrogen",
    "hydrogen": "agy_hydrogen",
    "gemini-4-hydrogen": "agy_hydrogen",
    "ollama_qwen": "ollama_qwen",
    "ollama": "ollama_qwen",
    "qwen": "ollama_qwen",
    "qwen3-jev": "ollama_qwen",
    "claude_haiku": "claude_haiku",
    "haiku": "claude_haiku",
    "claude_sonnet": "claude_sonnet",
    "sonnet": "claude_sonnet",
    "claude_opus": "claude_opus",
    "opus": "claude_opus",
    "claude_fable": "claude_fable",
    "fable": "claude_fable",
}


def _set_route(decision: dict[str, Any], rk: str, eff: str) -> None:
    rk, _orig = jrc_gate.substitute_route(rk)  # ör. claude_fable → claude_opus (kota ikamesi)
    eff = _fast_mode_effort(eff)
    prof = ROUTE_PROFILES[rk]
    decision["tool"] = prof["tool"]
    decision["route_key"] = rk
    decision["effort"] = eff
    decision["model"] = agy_model_for(prof["model"], eff) if prof["tool"] == "agy" else prof["model"]
    decision["label"] = prof["label"]
    decision["decision_model"] = f"{director_name().lower()}_director"


def apply_director_route(work_order: str, decision: dict[str, Any] | None) -> str:
    """İş emrinin ilk satırındaki `[ROTA: ... | EFOR: ...]` etiketini ayrıştırır,
    `decision` sözlüğünü yerinde günceller ve etiketi çıkarılmış iş emrini döndürür.
    Rota yöneticinin ailesiyle sınırlıdır (Opus → claude_*, Argon → agy_*).
    """
    fx = fixed_executor()
    if fx:
        # Sabit yürütücü: etiket ne derse desin rota politikadakidir; etiket yine metinden çıkarılır.
        if decision is not None:
            _set_route(decision, fx[0], fx[1])
        if not work_order:
            return work_order
        cleaned = _ROTA_TAG_RE.sub("", work_order, count=1).lstrip("\r\n ")
        return cleaned or work_order
    if not work_order:
        return work_order
    lines = work_order.lstrip().splitlines()
    if not lines:
        return work_order
    tool = executor_tool()
    family = _rota_options(tool)
    default_rk = {"claude": "claude_sonnet", "ollama": "ollama_qwen"}.get(tool, "agy_argon")
    m = _ROTA_TAG_RE.match(lines[0])
    if not m:
        m = _ROTA_TAG_RE.search("\n".join(lines[:3]))
    cleaned_order = work_order
    if m:
        raw_rk = m.group(1).strip().lower()
        raw_eff = m.group(2).strip().lower()
        rk = _ROTA_ALIASES.get(raw_rk)
        if not rk:
            for k in family:
                if k.split("_", 1)[1] in raw_rk:
                    rk = k
                    break
        if rk not in family:
            rk = default_rk
        eff = raw_eff if raw_eff in EFFORT_ORDER else ROUTE_PROFILES[rk]["default_effort"]
        cleaned_order = _ROTA_TAG_RE.sub("", work_order, count=1).lstrip("\r\n ")
        if decision is not None:
            _set_route(decision, rk, eff)
    elif decision is not None:
        rk_cur = decision.get("route_key") if decision.get("route_key") in ROUTE_PROFILES else default_rk
        if decision.get("tool") != tool:
            rk_cur = default_rk
        eff = decision.get("effort") if decision.get("effort") in EFFORT_ORDER else "medium"
        _set_route(decision, rk_cur, eff)
    return cleaned_order or work_order


_apply_director_route = apply_director_route


def plan(task: str, decision: dict[str, Any] | None, cwd: Path, session: str | None = None,
         on_start: Callable[[subprocess.Popen], None] | None = None,
         allowed_user_id: int | None = None) -> str:
    """Yürütücü için iş emrini ve alt model/efor seçimini yöneticiye (Opus → claude, Argon → agy) yazdırır."""
    emir_ctx = jrc_context.build_emir_context_block(task, allowed_user_id=allowed_user_id)
    emir_section = f"\nReferans verilen önceki emir bağlamı:\n{emir_ctx}\n" if emir_ctx else ""
    d_tool = executor_tool()
    d_name = director_name()
    fam = {"claude": "Claude Code (`claude`)", "ollama": "yerel Ollama (`ollama`)"}.get(d_tool, "Antigravity (`agy`)")
    fx = fixed_executor()
    recon = (
        "Önce `.jrc_context.md` başını (ilk ~60 satır) ve görevle ilgili kısımları Grep ile kontrol et; tamamını okuma.\n"
        "Gerekiyorsa ilgili dosyalara salt-okunur bak (dosya değiştirme/yan etkili komut yok). "
        "Emin olmadığın şeyi kesinmiş gibi yazma; \"şunu doğrula\" diye yürütücüye bırak.\n"
        "Yürütücü senin gördüklerini görmeyecek, yalnızca iş emrini ve görevi okuyacak."
    )
    if fx:
        prompt = f"""Sen JEV iş akışının yöneticisisin ({d_name}). Görevi sen YAPMIYORSUN; sabit yürütücü yapacak.
Yürütücü: {_executor_line(decision)}
Çalışma dizini: {cwd}

Kullanıcının görevi:
<gorev>
{task}
</gorev>
{emir_section}
{recon}

{_fixed_executor_hint(fx[0])}
Yalnızca iş emrini yaz (rota/efor etiketi YAZMA, giriş cümlesi, açıklama ya da soru ekleme).
İş emrini **İNGİLİZCE** yaz (kullanıcının görevi Türkçe olsa bile); dosya adı, komut, kullanıcıya gidecek Türkçe metin/etiket gibi birebir korunması gereken değerleri olduğu gibi bırak.
Biçim: `Goal:`, `Steps:`, `Caution:`, `Done when:` başlıklarının her biri tek satırlık madde(ler)dir (somut dosya/adres/komut adları ver).
En fazla 12 satır, satır başına en fazla ~200 karakter. Görev basitse daha da kısa yaz; adım uydurma.
Yürütücünün nihai cevabı (kullanıcıya gösterilen İşlem Sonucu) Türkçe olacak; bunu iş emrine yazmana gerek yok, sistem ekler."""
        return _ask_director(prompt, cwd, task, session=session, on_start=on_start)[:PLAN_LIMIT]
    prompt = f"""Sen JEV iş akışının yöneticisisin ({d_name}). Görevi sen YAPMIYORSUN; senin seçeceğin {fam} alt modeli yapacak.
Senin işin hem göreve en uygun `{d_tool}` alt modelini ve efor seviyesini seçmek hem de o ajan için kısa bir iş emri yazmaktır.

Çalışma dizini: {cwd}
Yürütücü ajan: {_executor_line(decision)}

Kullanıcının görevi:
<gorev>
{task}
</gorev>
{emir_section}
{recon}

Yanıtının **ilk satırına** mutlaka göreve en uygun `{d_tool}` profilini ve eforunu şu biçimde yaz:
{_rota_tag_line(d_tool)}
Model seçim kriterleri (işi yapabilecek en hafif modeli seç):
{_rota_criteria_text(d_tool)}

Etiketin altındaki satırlara iş emrini yaz; `Amaç:`, `Yol:`, `Dikkat:`, `Bitti:` başlıklarının her biri tek satırlık madde(ler) olsun (somut dosya/adres/komut adları ver).
En fazla 18 satır; görev basitse daha kısa yaz, adım uydurma. Giriş cümlesi, açıklama ya da soru ekleme."""
    return _ask_director(prompt, cwd, task, session=session, on_start=on_start)[:PLAN_LIMIT]


class Prefetch:
    """İş emrini jrc kararıyla PARALEL hazırlar: görev gelir gelmez yönetici yazmaya başlar.

    Karar geldiğinde yönetici gerekiyorsa run(prefetch=...) sonucu bekler; gerekmiyorsa
    (basit görev / yürütücü zaten yönetici model / yönetici kapalı) cancel() süreci öldürür.
    """

    def __init__(self, task: str, cwd: Path, allowed_user_id: int | None = None) -> None:
        self.session = str(uuid.uuid4()) if config().get("reuse_session", True) else None
        self.started = time.perf_counter()
        self._task, self._cwd, self._allowed_user_id = task, cwd, allowed_user_id
        self._proc: subprocess.Popen | None = None
        self._cancelled = False
        self._result = ""
        self._error: BaseException | None = None
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._work, daemon=True)
        self._thread.start()

    def _on_start(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._proc = proc
            if self._cancelled:
                proc.kill()

    def _work(self) -> None:
        try:
            self._result = plan(
                self._task, None, self._cwd, session=self.session,
                on_start=self._on_start, allowed_user_id=self._allowed_user_id,
            )
        except BaseException as exc:  # noqa: BLE001 — iş parçacığında her hata sonuca taşınır
            self._error = exc

    def result(self) -> str:
        """İş emrini bekler ve döndürür; hata varsa yükseltir."""
        while self._thread.is_alive():
            self._thread.join(0.2)  # Ctrl+C ana iş parçacığında yakalanabilsin
        if self._error:
            raise self._error
        return self._result

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            if self._proc and self._proc.poll() is None:
                self._proc.kill()


def start_prefetch(task: str, cwd: Path, allowed_user_id: int | None = None) -> Prefetch | None:
    """Yönetici açıksa ve ön-hazırlık izinliyse iş emrini hemen arka planda başlatır."""
    cfg = config()
    if not cfg.get("enabled") or not cfg.get("prefetch", True):
        return None
    try:
        return Prefetch(task, cwd, allowed_user_id=allowed_user_id)
    except Exception:
        return None


def resolve_prefetch(pf: Prefetch | None, decision: dict[str, Any]) -> Prefetch | None:
    """Karar geldi: yönetici gerekmiyorsa ön-hazırlığı iptal eder; gerekiyorsa onu döndürür."""
    if pf is None:
        return None
    if active_for(decision):
        return pf
    pf.cancel()
    return None


def new_report_path() -> Path:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    return REPORT_DIR / f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}.md"


def executor_brief(work_order: str, report_path: Path) -> str:
    """Yürütücünün sistem istemine / görev metnine eklenecek yönetici talimatı."""
    return (
        f"\n\n[JEV director ({director_name()}) work order — do this task according to the plan below. "
        "If the plan conflicts with reality, follow reality and note the difference in your report.]\n"
        f"{work_order}\n\n"
        "[Memory rule] You may read '.jrc_context.md' (head / grep only) but NEVER write to it; the director "
        f"({director_name()}) writes the shared note afterwards. At the end, write a short plain-text report to: "
        f"{report_path}\n"
        "Report: what you did, which files/records/addresses changed, what you verified, what is missing or failed.\n"
        "[Output language] Instructions are in English, but your FINAL ANSWER to the user (the 'İşlem Sonucu' shown "
        "in the JRC web console) MUST be in TURKISH: clear full sentences summarising the work and findings."
    )


def job_timeout() -> float | None:
    """Tek seferlik (-p / worker) yürütücü iş zaman aşımı (sn). <=0 ise sınırsız."""
    env_val = os.environ.get("JRC_JOB_TIMEOUT", "").strip()
    raw: Any = env_val if env_val else jrc_gate.load_policy().get("job_timeout_s")
    if raw is None:
        raw = config().get("job_timeout_s", 1500)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        val = 1500.0
    return val if val > 0 else None


def collect_process_tree(root_pid: int) -> list[int]:
    """`root_pid` altındaki tüm soy ağacını yapraklardan köke doğru (post-order) döndürür.

    `agy` arka plan görevlerini ayrı PTY/PGID altında başlattığı için yalnız `os.killpg`
    yetmez; `/proc/<pid>/stat` üzerinden PPID zinciri taranmalıdır.
    """
    children_map: dict[int, list[int]] = {}
    alive: set[int] = set()
    try:
        entries = os.listdir("/proc")
    except OSError:
        entries = []
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
            rparen = stat.rfind(")")
            if rparen == -1:
                continue
            ppid = int(stat[rparen + 2 :].split()[1])
            children_map.setdefault(ppid, []).append(pid)
            alive.add(pid)
        except (OSError, ValueError, IndexError):
            continue

    order: list[int] = []
    seen: set[int] = set()

    def _dfs(p: int) -> None:
        if p in seen:
            return
        seen.add(p)
        for child in children_map.get(p, ()):
            _dfs(child)
        if p in alive:
            order.append(p)

    _dfs(root_pid)
    return order


def _pid_running(pid: int) -> bool:
    """Süreç hâlâ yaşıyor mu (zombi 'Z'/'X' durumundakiler bitmiş sayılır)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        rparen = stat.rfind(")")
        if rparen == -1:
            return False
        state = stat[rparen + 2 :].split()[0]
        return state not in ("Z", "X", "x")
    except OSError:
        return False


def terminate_process_tree(root_pid: int, grace_s: float = 3.0) -> list[int]:
    """`root_pid` ve tüm alt süreç ağacını önce SIGTERM, gerekirse SIGKILL ile sonlandırır."""
    targets = collect_process_tree(root_pid)
    if not targets:
        return []
    # Önce yaprakları (alt görevleri) sonlandır, en son kök süreci kapat ki PPID zinciri kopmasın.
    for pid in targets[:-1]:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass

    tracked = set(targets)
    leaf_deadline = time.monotonic() + min(0.5, max(0.1, grace_s * 0.25))
    while time.monotonic() < leaf_deadline:
        if not any(_pid_running(pid) for pid in targets[:-1]):
            break
        time.sleep(0.05)

    try:
        os.kill(targets[-1], signal.SIGTERM)
    except OSError:
        pass

    deadline = time.monotonic() + max(0.1, grace_s)
    while time.monotonic() < deadline:
        tracked.update(collect_process_tree(root_pid))
        still_alive = [pid for pid in tracked if _pid_running(pid)]
        if not still_alive:
            return sorted(tracked)
        time.sleep(0.1)

    tracked.update(collect_process_tree(root_pid))
    for pid in tracked:
        if _pid_running(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    kill_deadline = time.monotonic() + 1.0
    while time.monotonic() < kill_deadline:
        if not any(_pid_running(pid) for pid in tracked):
            break
        time.sleep(0.05)
    return sorted(tracked)


_AGY_TOOL_LABELS: dict[str, str] = {
    "read_file": "Read",
    "view_file": "Read",
    "edit_file": "Edit",
    "replace_file_content": "Edit",
    "multi_replace_file_content": "Edit",
    "sed_file": "Edit",
    "write_file": "Write",
    "write_to_file": "Write",
    "grep_search": "Grep",
    "find_by_name": "Glob",
    "list_dir": "ListDir",
    "search_web": "WebSearch",
    "invoke_subagent": "Subagent",
}

_TOOL_SUMMARY_KEYS: tuple[str, ...] = (
    "file_path",
    "Path",
    "TargetFile",
    "AbsolutePath",
    "DirectoryPath",
    "notebook_path",
    "path",
    "pattern",
    "Pattern",
    "Query",
    "query",
    "url",
    "Url",
    "skill",
    "description",
    "Role",
    "subagent_type",
    "TypeName",
    "prompt",
)


def _one_line(text: Any, limit: int = 120) -> str:
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[:limit] + "…"


def format_tool_call(name: str, params: Any) -> str:
    """Claude veya Antigravity (agy) araç çağrısını okunur tek satıra çevirir."""
    p = params if isinstance(params, dict) else {}
    raw_name = (name or "tool").strip()

    if raw_name in ("Bash", "run_command"):
        cmd_str = p.get("command") or p.get("CommandLine") or p.get("cmd") or ""
        short = _one_line(cmd_str, 120)
        return f"▶ Bash: {short}" if short else "▶ Bash"

    if raw_name == "send_command_input":
        inp = _one_line(p.get("Input") or "", 120)
        return f"▶ Girdi: {inp}" if inp else "▶ Girdi"

    if raw_name == "update_steps":
        steps = p.get("steps")
        if isinstance(steps, list):
            active = [
                _one_line(s.get("title"), 100)
                for s in steps
                if isinstance(s, dict) and s.get("status") == "in_progress" and s.get("title")
            ]
            if active:
                return f"🔧 Adım: {', '.join(active)[:120]}"
        return ""

    if raw_name == "manage_task":
        act = _one_line(p.get("Action") or "", 40)
        return f"🔧 Görev: {act}" if act else "🔧 manage_task"

    if raw_name == "call_mcp_tool":
        srv = _one_line(p.get("ServerName") or "", 40)
        tl = _one_line(p.get("ToolName") or "", 60)
        target = f"{srv}.{tl}".strip(".")
        return f"🔧 MCP: {target}" if target else "🔧 MCP"

    label = _AGY_TOOL_LABELS.get(raw_name, raw_name)

    if label in ("Grep", "Glob"):
        pat = p.get("pattern") or p.get("Pattern") or p.get("Query") or p.get("query") or ""
        where = p.get("path") or p.get("SearchPath") or p.get("SearchDirectory") or ""
        if pat and where:
            detail = _one_line(f"{pat} ({where})", 120)
        else:
            detail = _one_line(pat or where, 120)
        return f"🔧 {label}: {detail}" if detail else f"🔧 {label}"

    detail = ""
    for k in _TOOL_SUMMARY_KEYS:
        val = p.get(k)
        if val is not None and str(val).strip():
            detail = _one_line(val, 120)
            break
    if not detail:
        for val in p.values():
            if isinstance(val, (str, int, float)) and str(val).strip():
                detail = _one_line(val, 120)
                break

    return f"🔧 {label}: {detail}" if detail else f"🔧 {label}"


def _is_stream_json_cmd(cmd: list[str]) -> bool:
    for i, arg in enumerate(cmd):
        if arg == "--output-format=stream-json":
            return True
        if arg == "--output-format" and i + 1 < len(cmd) and cmd[i + 1] == "stream-json":
            return True
    return False


class StreamLineFormatter:
    """`claude --output-format stream-json --verbose` ve `agy --output-format stream-json`
    NDJSON satırlarını canlı okunur araç/durum satırlarına ve düz metin nihai cevaba çevirir."""

    def __init__(self) -> None:
        self._pending_text: str = ""
        self._emitted_activity: bool = False
        self._agy_seen_tools: set[tuple[str, Any]] = set()
        self._agy_text_buf: dict[tuple[str, Any], list[str]] = {}

    def _flush_pending_as_comment(self) -> list[str]:
        if not self._pending_text:
            return []
        short = _one_line(self._pending_text, 160)
        self._pending_text = ""
        if short:
            self._emitted_activity = True
            return [f"💬 {short}\n"]
        return []

    def feed(self, line: str) -> str:
        stripped = line.strip()
        if not stripped:
            return ""
        if not stripped.startswith("{"):
            out = self._flush_pending_as_comment()
            return "".join(out) + line

        try:
            evt = json.loads(stripped)
        except ValueError:
            out = self._flush_pending_as_comment()
            return "".join(out) + line
        if not isinstance(evt, dict):
            out = self._flush_pending_as_comment()
            return "".join(out) + line

        # ── Claude Code stream-json (`type` alanı) ──
        if "type" in evt:
            etype = evt.get("type")
            if etype == "assistant":
                msg = evt.get("message")
                content = msg.get("content") if isinstance(msg, dict) else None
                is_subagent = bool(evt.get("parent_tool_use_id"))
                out = []
                if isinstance(content, list):
                    for item in content:
                        if not isinstance(item, dict):
                            continue
                        itype = item.get("type")
                        if itype == "text":
                            txt = str(item.get("text") or "").strip()
                            if not txt:
                                continue
                            if is_subagent:
                                short = _one_line(txt, 160)
                                if short:
                                    self._emitted_activity = True
                                    out.append(f"💬 {short}\n")
                            else:
                                out.extend(self._flush_pending_as_comment())
                                self._pending_text = txt
                        elif itype == "tool_use":
                            out.extend(self._flush_pending_as_comment())
                            tline = format_tool_call(str(item.get("name") or "tool"), item.get("input"))
                            if tline:
                                self._emitted_activity = True
                                out.append(tline + "\n")
                return "".join(out)

            if etype == "result":
                res_txt = str(evt.get("result") or "").strip()
                if not res_txt and evt.get("is_error"):
                    errs = evt.get("errors")
                    if isinstance(errs, list) and errs:
                        res_txt = "\n".join(str(e).strip() for e in errs if str(e).strip())
                    elif evt.get("error"):
                        res_txt = str(evt.get("error")).strip()
                if not res_txt and self._pending_text:
                    res_txt = self._pending_text
                out = []
                if self._pending_text and res_txt and self._pending_text != res_txt:
                    out.extend(self._flush_pending_as_comment())
                else:
                    self._pending_text = ""
                if not res_txt:
                    return "".join(out)
                if res_txt.lower() == "interrupted":
                    res_txt = "error: interrupted"
                prefix = "\n" if (self._emitted_activity or out) else ""
                return "".join(out) + f"{prefix}{res_txt}\n"

            if etype == "error":
                out = self._flush_pending_as_comment()
                err_obj = evt.get("error")
                err_msg = (
                    str(err_obj.get("message") or "").strip()
                    if isinstance(err_obj, dict)
                    else str(err_obj or evt.get("message") or "").strip()
                )
                if err_msg:
                    if err_msg.lower() == "interrupted":
                        err_msg = "error: interrupted"
                    out.append(f"{err_msg}\n")
                return "".join(out)

            if etype in ("system", "user", "rate_limit_event", "stream_event", "progress"):
                return ""

        # ── Antigravity (agy) stream-json (`event` alanı) ──
        if "event" in evt:
            aev = evt.get("event")
            if aev == "init":
                return ""

            if aev == "step_update":
                su = evt.get("step_update")
                if not isinstance(su, dict):
                    return ""
                stype = su.get("step_type")
                state = str(su.get("state") or "").upper()
                key = (str(su.get("conversation_id") or ""), su.get("step_index"))
                out = []
                if stype == "tool":
                    if key not in self._agy_seen_tools and state in ("ACTIVE", "DONE"):
                        self._agy_seen_tools.add(key)
                        out.extend(self._flush_pending_as_comment())
                        tinfo = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                        tname = str(su.get("tool_name") or tinfo.get("name") or "tool")
                        tline = format_tool_call(tname, tinfo.get("parameters"))
                        if tline:
                            self._emitted_activity = True
                            out.append(tline + "\n")
                    return "".join(out)
                if stype == "agent_response":
                    delta = su.get("text_delta")
                    if isinstance(delta, str) and delta:
                        self._agy_text_buf.setdefault(key, []).append(delta)
                    if state == "DONE":
                        chunks = self._agy_text_buf.pop(key, None)
                        full_txt = "".join(chunks).strip() if chunks else ""
                        if full_txt:
                            out.extend(self._flush_pending_as_comment())
                            self._pending_text = full_txt
                    return "".join(out)
                return ""

            if aev == "result":
                robj = evt.get("result") if isinstance(evt.get("result"), dict) else {}
                status = str(robj.get("status") or "").upper()
                resp_txt = str(robj.get("response") or "").strip()
                err_txt = str(robj.get("error") or "").strip()
                out = []
                if status == "ERROR":
                    if self._pending_text and self._pending_text != resp_txt:
                        out.extend(self._flush_pending_as_comment())
                    else:
                        self._pending_text = ""
                    if resp_txt:
                        prefix = "\n" if (self._emitted_activity or out) else ""
                        out.append(f"{prefix}{resp_txt}\n")
                    if err_txt:
                        fmt_err = err_txt if err_txt.lower().startswith("error:") else f"error: {err_txt}"
                        out.append(f"{fmt_err}\n")
                    return "".join(out)

                if not resp_txt and self._pending_text:
                    resp_txt = self._pending_text
                if self._pending_text and resp_txt and self._pending_text != resp_txt:
                    out.extend(self._flush_pending_as_comment())
                else:
                    self._pending_text = ""
                if not resp_txt:
                    return "".join(out)
                prefix = "\n" if (self._emitted_activity or out) else ""
                return "".join(out) + f"{prefix}{resp_txt}\n"

        out = self._flush_pending_as_comment()
        return "".join(out) + line

    def finish(self) -> str:
        parts: list[str] = []
        for chunks in self._agy_text_buf.values():
            t = "".join(chunks).strip()
            if t:
                if self._pending_text:
                    parts.extend(self._flush_pending_as_comment())
                self._pending_text = t
        self._agy_text_buf.clear()
        if self._pending_text:
            prefix = "\n" if (self._emitted_activity or parts) else ""
            parts.append(f"{prefix}{self._pending_text}\n")
            self._pending_text = ""
        return "".join(parts)


def run_cmd_with_timeout(
    cmd: list[str],
    cwd: Path,
    capture: bool = False,
    timeout_s: float | None = None,
    stdin: int | None = None,
    line_formatter: Callable[[str], str] | None = None,
) -> tuple[int, str, bool]:
    """Komutu çalıştırır; `timeout_s` aşılırsa tüm alt süreç ağacını öldürüp (124, tail, True) döndürür."""
    tail = ""
    timed_out = threading.Event()
    stream_fmt: StreamLineFormatter | None = None
    if capture and line_formatter is None and _is_stream_json_cmd(cmd):
        stream_fmt = StreamLineFormatter()
        eff_formatter: Callable[[str], str] | None = stream_fmt.feed
    else:
        eff_formatter = line_formatter

    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        stdin=stdin,
        stdout=subprocess.PIPE if capture else None,
        text=True if capture else False,
        bufsize=1 if capture else -1,
        errors="replace" if capture else None,
    )

    timer: threading.Timer | None = None
    if timeout_s is not None and timeout_s > 0:
        def _on_timeout() -> None:
            timed_out.set()
            terminate_process_tree(proc.pid)

        timer = threading.Timer(timeout_s, _on_timeout)
        timer.daemon = True
        timer.start()

    try:
        if capture:
            assert proc.stdout is not None
            try:
                for raw_line in iter(proc.stdout.readline, ""):
                    out_line = eff_formatter(raw_line) if eff_formatter is not None else raw_line
                    if out_line:
                        sys.stdout.write(out_line)
                        sys.stdout.flush()
                        tail = (tail + out_line)[-6000:]
                if stream_fmt is not None:
                    rem = stream_fmt.finish()
                    if rem:
                        sys.stdout.write(rem)
                        sys.stdout.flush()
                        tail = (tail + rem)[-6000:]
            finally:
                proc.stdout.close()
        rc = proc.wait()
    except KeyboardInterrupt:
        terminate_process_tree(proc.pid, grace_s=1.0)
        proc.wait()
        raise
    finally:
        if timer is not None:
            timer.cancel()
            if timed_out.is_set() and timer.is_alive():
                timer.join(timeout=5.0)

    if timed_out.is_set():
        msg = f"\n⏱️ İş zaman aşımı ({timeout_s:g} sn): takılı alt süreç ağacı sonlandırıldı.\n"
        sys.stdout.write(msg)
        sys.stdout.flush()
        tail = (tail + msg)[-6000:]
        return 124, tail, True
    return rc, tail, False


def _run_executor(
    cmd: list[str], cwd: Path, capture: bool, timeout_s: float | None = None
) -> tuple[int, str]:
    """Yürütücüyü çalıştırır; capture=True ise çıktıyı ekrana aktarırken son kısmını saklar."""
    eff_stdin = subprocess.DEVNULL if capture else None
    rc, tail, _ = run_cmd_with_timeout(
        cmd, cwd, capture=capture, timeout_s=timeout_s, stdin=eff_stdin
    )
    return rc, tail


def _file_changes(cwd: Path) -> dict[str, list[str]]:
    """Görev öncesi kaydedilen anlık görüntüye göre değişen dosyalar (hafıza dosyaları hariç)."""
    try:
        old = jrc_context.load_state(cwd).get("file_snapshot", {})
        changes = jrc_context.detect_file_changes(old, jrc_context.scan_project_files(cwd))
    except Exception:
        return {}
    skip = {jrc_context.CONTEXT_FILENAME, jrc_context.STATE_FILENAME}
    return {k: [p for p in v if Path(p).name not in skip][:40] for k, v in changes.items() if v}


def write_note(
    task: str,
    decision: dict[str, Any],
    cwd: Path,
    work_order: str,
    report: str,
    output_tail: str,
    exit_code: int,
    session: str | None = None,
) -> str | None:
    """Yöneticiye 'Ortak Notlar' satırını yazdırır ve .jrc_context.md'ye ekler. Not yoksa None.

    session verilirse iş emri oturumuna devam edilir: görev ve iş emri yeniden gönderilmez.
    """
    changes = _file_changes(cwd)
    changes_txt = json.dumps(changes, ensure_ascii=False) if changes else "yok / tespit edilmedi"
    if session:
        try:
            note = _clean_note(_ask_director(_note_prompt_resumed(decision, report, output_tail, exit_code, changes_txt),
                                             cwd, task, session=session, resume=True))
            if note:
                jrc_context.append_user_note(cwd, note)
            return note
        except Exception:
            pass  # oturum bulunamadı vb. → tam istemle tekrar dene
    prompt = f"""Sen JEV iş akışının yöneticisisin. Verdiğin iş emrini başka bir ajan uyguladı; şimdi sonucu denetleyip
projenin ortak hafızasına (`.jrc_context.md` → 'Ortak Notlar') girecek notu yazacaksın. Bu notu ileride aynı
projede çalışacak ajanlar okuyacak; onlara neyin değiştiğini ve neye dikkat etmeleri gerektiğini söylemeli.

Çalışma dizini: {cwd}
Yürütücü ajan: {_executor_line(decision)} (çıkış kodu: {exit_code})

Kullanıcının görevi:
<gorev>
{task}
</gorev>

Senin iş emrin:
<is_emri>
{work_order}
</is_emri>

Yürütücünün raporu (boşsa rapor bırakmadı):
<rapor>
{report[:6000]}
</rapor>

Yürütücü çıktısının sonu (yalnızca tek seferlik modda dolu):
<cikti>
{output_tail[-3000:]}
</cikti>

Çalışma dizininde değişen dosyalar: {changes_txt}

{NOTE_RULES}"""
    note = _clean_note(_ask_director(prompt, cwd, task))
    if note:
        jrc_context.append_user_note(cwd, note)
    return note


NOTE_RULES = f"""Raporu olduğu gibi kabul etme: değişen dosyalara okuma araçlarınla bakıp iddiaları doğrulayabildiğin kadar doğrula.
Doğrulayamadığın şeyi "rapora göre" diye belirt. İş yarım kaldıysa ya da başarısızsa bunu ve kalan işi açıkça yaz.

Notu şu biçimde ver:
- Tek satır, düz metin; tarih/saat ekleme (sistem ekler). Uzunluk işin büyüklüğüyle orantılı olsun:
  küçük bir düzeltme için bir cümle yeter, üst sınır ~600 karakter.
- Somut ol: değişen dosya yolları, kayıt numaraları, adresler, alınan mimari karar ve nedeni.
- Yalnızca ileride işe yarayacak olanı yaz; zararsız yan etkileri, "kalan iş yok" gibi boş teyitleri
  ve iş emrinde zaten yazan kuralları tekrarlama.
- Görev yalnızca bir sorgu/kontrol idiyse ve kalıcı hiçbir şey değişmediyse sadece {NO_NOTE} yaz.
Yalnızca not satırını (ya da {NO_NOTE}) yaz; başka hiçbir şey ekleme."""


def _note_prompt_resumed(decision: dict[str, Any], report: str, output_tail: str, exit_code: int,
                         changes_txt: str) -> str:
    """Aynı oturumda devam ederken kısa not istemi: görev ve iş emri zaten bağlamda."""
    return f"""Yürütücü ({_executor_line(decision)}) verdiğin iş emrini uyguladı (çıkış kodu: {exit_code}).
Şimdi sonucu denetleyip `.jrc_context.md` → 'Ortak Notlar' için notu yaz.

Yürütücünün raporu (boşsa rapor bırakmadı):
<rapor>
{report[:6000]}
</rapor>

Yürütücü çıktısının sonu (yalnızca tek seferlik modda dolu):
<cikti>
{output_tail[-3000:]}
</cikti>

Değişen dosyalar: {changes_txt}

{NOTE_RULES}"""


def _clean_note(raw: str) -> str | None:
    note = " ".join(raw.split())
    if note.startswith("- "):
        note = note[2:]
    if not note or note.strip(" .`*").upper() == NO_NOTE:
        return None
    return note


def _say(msg: str) -> None:
    print(f"\033[35m🎬 Yönetici ({director_name()}):\033[0m {msg}", file=sys.stderr)


def run(
    task: str,
    decision: dict[str, Any],
    cwd: Path,
    print_mode: bool,
    build_cmd: Callable[[str | None], list[str]],
    prefetch: Prefetch | None = None,
    allowed_user_id: int | None = None,
    cmd_wrapper: Callable[[list[str], Path | None], tuple[list[str], Path | None, Callable[[], None] | None]] | None = None,
    timeout_s: float | None = None,
    resume_session: str | None = None,
    reuse_work_order: str | None = None,
    skip_note_if: Callable[[int, str], bool] | None = None,
    state_out: dict[str, Any] | None = None,
) -> int:
    """Yönetimli çalıştırma: yönetici iş emri → yürütücü → yönetici notu (aynı oturum). Yürütücünün çıkış kodunu döndürür.

    build_cmd(brief) seçilen yürütücünün komutunu üretir; brief=None yönetimsiz (eski) komuttur.
    """
    eff_timeout = timeout_s if timeout_s is not None else (job_timeout() if print_mode else None)
    work_order = ""
    session: str | None = None
    try:
        if resume_session is not None:
            session = resume_session
            _say("kesilen oturuma devam ediliyor…")
            try:
                resume_prompt = (
                    "Yürütücü çalışırken `error: interrupted` ile yarıda kesildi. "
                    + ("" if fixed_executor() else f"İlk satırda `{_rota_tag_line()}` etiketini ve ")
                    + "alt satırlarda önceki iş emrini koruyarak (gerekiyorsa kaldığı yerden devam edecek şekilde güncelleyerek) "
                    "yürütücü için iş emrini yeniden ver. Yalnızca etiketi ve iş emrini yaz."
                )
                work_order = _ask_director(resume_prompt, cwd, task, session=session, resume=True)[:PLAN_LIMIT]
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                if reuse_work_order:
                    _say(f"\033[33moturum devam ettirilemedi ({str(exc)[:120]}); önceki iş emriyle yeniden deneniyor.\033[0m")
                    work_order = reuse_work_order
                else:
                    raise
        elif prefetch is not None:
            session = prefetch.session
            waited = time.perf_counter() - prefetch.started
            _say(f"iş emri (karar ile paralel, {waited:.0f} sn önce başladı) bekleniyor…")
            work_order = prefetch.result()
            session = _resolve_session_id(session)
        else:
            session = str(uuid.uuid4()) if config().get("reuse_session", True) else None
            _say("iş emri hazırlanıyor…")
            work_order = plan(task, decision, cwd, session=session, allowed_user_id=allowed_user_id)
            session = _resolve_session_id(session)
    except KeyboardInterrupt:
        if prefetch is not None:
            prefetch.cancel()
        raise
    except Exception as exc:
        _say(f"\033[33miş emri alınamadı ({str(exc)[:160]}); görev yönetimsiz çalıştırılıyor.\033[0m")
    if not work_order:
        raw_fallback = build_cmd(None)
        cleanup_fb: Callable[[], None] | None = None
        if cmd_wrapper is not None:
            raw_fallback, _, cleanup_fb = cmd_wrapper(raw_fallback, None)
        try:
            rc_fb, tail_fb, _ = run_cmd_with_timeout(
                raw_fallback,
                cwd,
                capture=print_mode,
                timeout_s=eff_timeout,
                stdin=subprocess.DEVNULL if print_mode else None,
            )
            if state_out is not None:
                state_out.update({"session": session, "work_order": "", "tail": tail_fb, "user_cancelled": False})
            return rc_fb
        finally:
            if cleanup_fb:
                cleanup_fb()

    work_order = apply_director_route(work_order, decision)
    _say(
        f"seçilen yürütücü model: \033[1;36m{decision.get('tool', 'agy')} → {decision.get('model')} "
        f"({decision.get('label', '')})\033[0m · efor=\033[33m{decision.get('effort')}\033[0m"
    )
    print(f"\033[2m{work_order}\033[0m\n", file=sys.stderr)
    report_path = new_report_path()
    cleanup_fn: Callable[[], None] | None = None
    if cmd_wrapper is not None:
        report_path.touch(exist_ok=True)
        _, sandbox_report_path, cleanup_probe = cmd_wrapper([], report_path)
        if cleanup_probe:
            cleanup_probe()
        effective_report = sandbox_report_path or report_path
        cmd = build_cmd(executor_brief(work_order, effective_report))
        cmd, _, cleanup_fn = cmd_wrapper(cmd, report_path)
    else:
        cmd = build_cmd(executor_brief(work_order, report_path))

    exit_code, tail, user_cancelled = 130, "", False
    try:
        exit_code, tail = _run_executor(cmd, cwd, capture=print_mode, timeout_s=eff_timeout)
    except KeyboardInterrupt:
        user_cancelled = True
        print(file=sys.stderr)
    finally:
        if cleanup_fn:
            cleanup_fn()

    if state_out is not None:
        state_out.update(
            {
                "session": session,
                "work_order": work_order,
                "tail": tail,
                "user_cancelled": user_cancelled,
            }
        )

    if not user_cancelled and skip_note_if is not None and skip_note_if(exit_code, tail):
        return exit_code

    try:
        report = report_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        report = ""
    try:
        _say("sonuç denetleniyor, ortak hafıza notu yazılıyor…")
        note = write_note(task, decision, cwd, work_order, report, tail, exit_code, session=session)
        _say(f"\033[32m✓ .jrc_context.md notu:\033[0m {note}" if note else "kalıcı değişiklik yok, not eklenmedi.")
    except KeyboardInterrupt:
        _say("not yazımı iptal edildi.")
    except Exception as exc:
        _say(f"\033[33mnot yazılamadı ({str(exc)[:160]}).\033[0m")
        if report:  # not kaybolmasın: yürütücü raporunu kaynağı belli olacak şekilde ekle
            jrc_context.append_user_note(
                cwd, f"({director_name()} yazamadı; {decision.get('model')} raporundan) " + " ".join(report.split())[:500]
            )
    return exit_code
