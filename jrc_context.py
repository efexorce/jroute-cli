#!/usr/bin/env python3
"""
JRC Ortak Hafıza Katmanı (jrc_context.py)

Git bağımsız, saf Python tabanlı ve sıfır cloud token maliyetli ortak hafıza modülü.
Claude Code ve Antigravity (agy) arasında proje bağlamı, görev geçmişi, dosya değişiklikleri
ve mimari kararları `.jrc_context.md` ve `.jrc_state.json` üzerinden senkronize eder.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

CONTEXT_FILENAME = ".jrc_context.md"
STATE_FILENAME = ".jrc_state.json"
MAX_HISTORY_ENTRIES = 12
MAX_USER_NOTES = 160
MAX_FILES_TO_SCAN = 800
MAX_SCAN_DEPTH = 6

IGNORE_DIRS = {
    ".git",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "__pycache__",
    ".cache",
    ".idea",
    ".vscode",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    "target",
    "bin",
    "obj",
    ".next",
    ".nuxt",
    ".output",
    "coverage",
    "context_hafiza",
}

IGNORE_FILES = {
    CONTEXT_FILENAME,
    STATE_FILENAME,
    ".DS_Store",
}

IGNORE_EXTENSIONS = {
    ".pyc",
    ".pyo",
    ".pyd",
    ".so",
    ".dll",
    ".dylib",
    ".exe",
    ".bin",
    ".lock",
    ".log",
    ".tmp",
    ".swp",
}

USER_NOTES_START = "<!-- USER_NOTES_START -->"
USER_NOTES_END = "<!-- USER_NOTES_END -->"

CACHE_DIR = Path.home() / ".cache" / "jroute"
WEB_JOBS_DIR = CACHE_DIR / "web_jobs"
EMIR_SEQ_FILE = CACHE_DIR / "emir_seq.json"
EMIR_REF_RE = re.compile(r"\bem(?:i|İ|ı)r\s*(\d+)\b", re.IGNORECASE)
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]|\r")
EMIR_LOG_MAX_LINES = 60
EMIR_CONTEXT_MAX_CHARS = 4000

ROOT_DIR = Path(__file__).resolve().parent
CATEGORY_MEMORY_DIR_NAME = "context_hafiza"
CATEGORY_RULES_DIR = ROOT_DIR / CATEGORY_MEMORY_DIR_NAME / "yoneticiler"
CATEGORY_INDEX_FILENAME = "kategoriler_index.json"
CATEGORY_LAST_N = 5
CATEGORY_NOTES_START = "<!-- CATEGORY_NOTES_START -->"
CATEGORY_NOTES_END = "<!-- CATEGORY_NOTES_END -->"

# En fazla 50 kategori kuralına uygun, minimum sayıda (16 adet) çoklu-etiket destekli ana kategori
CATEGORY_DEFINITIONS: list[tuple[str, str, str]] = [
    (
        "eretna",
        "Eretna Store, eretnabot, eretna_bizimhesap yönetim/satış paneli, şubeler ve cihaz/aksesuar süreçleri",
        r"\beretna|eretnastore|eretnabot|eretna_bizimhesap|eretna_ajan|eretna_satis|\btarsus\b|\bmsh\b|ognlbank|bizimhesap|puloka|magsafe|\bhamza\b|\boğuzhan\b|\boguzhan\b|\bmehmet\s*sivritepe|\barda\b.*\bferah\b|cihaz_kaydet|eretna\.cihaz|tahsilat_bildirim|/satis\b|/eticaret\b|/yonetim/api/",
    ),
    (
        "gimapp",
        "gimapp.com platformu, gim paylaşımı/harita, bildirimler, SSO/IdP, Supabase ve bot etkileşimleri",
        r"\bgimapp|gim_birak|notify_followers_of_gim|wyugnxwrhaefzrbayevg|user_follows|\bgims\b|\bgim\s+bırak|\bgim\s+birak|\bgim\s+arama|gim_ayar|gim_konum|gim_url|@mustafaulker|comments_always_off|sso_idp|gimperi|rasgele\s+bir\s+noktada\s+rasgele\s+yeni\s+bir\s+kullanıcı",
    ),
    (
        "gezegengrup",
        "gezegengrup.com, kaniskarum.com, kaniskarum live, b2b.kaniskarum.com ve bayilik/tedarikçi süreçleri",
        r"\bgezegengrup|kaniskarum|kaniş\s*karum|\bb2b\b|live_members|live_yonetim|/live/yonetim|tedarikçi|tedarikci|bayilik|gezegen\s*araştırma",
    ),
    (
        "youtube",
        "YouTube kanalları (Gezegen Medya, @eretnastore, @merkezhaberajansi), Shorts üretimi/yükleme, Google Flow/Veo ve yt-dlp",
        r"\byoutube|yt-dlp|shorts_uret|gezegen\s*medya|gezegenmedya|merkezhaberajansi|\bmha\b|flow\.google|google\s*flow|\bveo\b|short\s*video|\bshorts\b|yukle\.py|token_eretna|transkript|containsSyntheticMedia|#trendingshorts|#viralaudio|\bklip\b|sonsuz_uyku_hasreti",
    ),
    (
        "blender",
        "Blender 3D mimari modelleme, DWG/ezdxf teknik çizim, 360 tur, teknik föy ve GPU render motoru",
        r"\bblender|tur360|dwg_uret|cizim_seti|model\.blend|ezdxf|foy\.py|motor\.py|projeler/blender|render_otomasyon|\.dwg\b|projeler/mha",
    ),
    (
        "kayserimimar",
        "kayserimimar.com, /render SaaS, KM-* siparişleri, krender DB, mimar ve taşeron ihale/teklif panosu",
        r"\bkayserimimar|krender|KM-[A-Z0-9]{6,}|_teklif|_pazar|\btaseron\b|\btaşeron\b|mimar_basvur|taseron_basvur|:8095|çizimi\s+olan|cizimi_olan|çizimi\s+olmayan|cizimi_olmayan|hazır\s+şablon|katalog\s+projesi|kuş\s+bakışı|mimar\s+fiyat\s+teklif|/render/",
    ),
    (
        "odoo",
        "Odoo ERP, fatura/cari/stok/kasa/virman, Vega e-Arşiv otomasyonu ve odoo_rpc",
        r"\bodoo|odoo_rpc|account\.move|res\.partner|sale\.order|stock\.picking|ir\.config_parameter|vega_taslak|vega_onay|vegayazilim|e-arşiv|earsiv|tyfat|virman\.py|\bcari\s+\d+|\bvkn\b|yazarkasa|garanti\s+pos|/yonetim\b",
    ),
    (
        "jev_jrc",
        "JEV Router (jrc, jrc_web, router.py, jrc_context, jrc_gate, jrc_policy), model/kota/hafıza yönetimi ve jev-cdp",
        r"\bjrc\b|\bjroute\b|jrc_web|jrc_director|jrc_context|jrc_gate|jrc_policy|jrc_tokens|jrc_usage|\brouter\.py\b|\bollaya\b|\bollama\b|typesafe|jev_cdp|web_jobs|yönetici\s+argon|argon-medium|kategoriismi_context_hafiza|\bdry-run\b|claude-opus|kota\s+ikamesi|429\s+RESOURCE_EXHAUSTED|weekly\s+limit",
    ),
    (
        "peribot",
        "Peribot (@teleperiBot), OpenClaw, WhatsApp/Telegram bildirim ve mesajlaşma akışları, Peri karakteri",
        r"\bperibot|teleperibot|peribotmesaj|\bteleperi\b|openclaw|whatsapp_paket|wa_bildirim|peri\s+dai\s+dai|perinin\s+görseli|peri\s+ile\s+ürettiğin|peri\s+karakteri|nuray_peri|telegramdan",
    ),
    (
        "gezegenradyo",
        "Gezegen Radyo, şarkı/müzik arşivi, dinleyici sayacı ve radyo mesaj süzgeci",
        r"\bgezegenradyo|gezegen\s*radyo|dinleyici\s+sayısı|mesajı\s+şikayet\s+et|sonsuz_uyku_hasreti",
    ),
    (
        "keabilgisayar",
        "keabilgisayar.com, blog, SEO ve trend içerik yazarlığı",
        r"\bkeabilgisayar|kea\s*bilgisayar",
    ),
    (
        "trendyol",
        "Trendyol, Hepsiburada, N11 pazaryeri entegrasyonları ve TY* sipariş/faturaları",
        r"\btrendyol|hepsiburada|\bn11\b|TY\d{8,}",
    ),
    (
        "geocubot",
        "Geocubot müşteri botu ve Hermes eklentileri",
        r"\bgeocubot|\bhermes\b",
    ),
    (
        "webler",
        "Diğer kurumsal web siteleri (kaysericimento, kayserikoskotel, petakimya, gizemparfum, safeparks, kayseritopluyemek, xaura, ai-kurul, sitler-nginx)",
        r"\bkaysericimento|kayserikoskotel|petakimya|gizemparfum|safeparks|kayseritopluyemek|xaura|ai-kurul|ai-open-board|sitler-nginx|eticaret-demo",
    ),
    (
        "sosyalmedya",
        "Instagram, Facebook (sahibinden38), TikTok, Reels ve sosyal medya paylaşım otomasyonları",
        r"\binstagram|facebook|\breels\b|sahibinden38|\btiktok\b|postbotu|sosyal\s+medya",
    ),
    (
        "eretnatrendyolsiparisleri",
        "Eretna Store Trendyol siparişleri, TY faturaları/e-Arşiv, kargo etiketi, WhatsApp sipariş bildirimleri",
        r"(?=[\s\S]*\beretna)(?=[\s\S]*(?:trendyol|TY\d{8,}|\b119\d{8}\b))|eretnatrendyolsiparisleri|eretnaty|\btrendyol\s+sipari[şs]|kargo\s+etiketi.*trendyol|trendyol.*kargo\s+etiketi",
    ),
    (
        "vega",
        "Vega e-Arşiv fatura kesimi, taslak oluşturma, onay, Chrome CDP (9222/vega_profil) ve mükerrer fatura kontrolü",
        r"\bvega|vegayazilim|vega_onay|vega_earsiv|vega_taslak|vega_profil|e-?ar[şs]iv|earsiv",
    ),
    (
        "setenayscollection",
        "Setenay's Collection web sitesi (setenayscollection.com), sosyal medya (FB/IG), postbotsetenay Meta uygulaması ve tanıtım içerikleri",
        r"setenays?\s*collection|setenay",
    ),
    (
        "opusqwen3",
        "Opus yönetici + yerel Ollama Qwen3 (qwen3-jev, qwen3:8b) yürütücü iş akışı, jrc_ollama_agent ve iş emri formatı",
        r"opusqwen3|opus\s*qwen|\bqwen3|qwen3-jev|qwen3:8b|jrc_ollama_agent",
    ),
    (
        "tiktok",
        "TikTok hesapları (@yeniekgelir vb.), TikTok canlı yayın (Restream/OBS/LIVE), video paylaşım kuyruğu ve canlı yayın beğeni otomasyonu (canlibegen.py)",
        r"\btiktok\b|yeniekgelir|canlibegen|tiktok-canli-begen|restream|tiktok\s+live|canl[ıi]\s+yay[ıi]n|yay[ıi]n\s+a[çc]|yay[ıi]n[ıi]\s+ba[şs]lat",
    ),
]

CATEGORY_NAMES: tuple[str, ...] = tuple(c[0] for c in CATEGORY_DEFINITIONS)
CATEGORY_DESC_MAP: dict[str, str] = {c[0]: c[1] for c in CATEGORY_DEFINITIONS}
_CATEGORY_COMPILED: list[tuple[str, re.Pattern[str]]] = [
    (c[0], re.compile(c[2], re.IGNORECASE)) for c in CATEGORY_DEFINITIONS
]
_PERIBOT_RULE_RE = re.compile(r"\[peribot kuralı:[\s\S]*?\]", re.IGNORECASE)
_CAT_CTX_BLOCK_RE = re.compile(r"\[Kategori Hafızası:[\s\S]*?\[/Kategori Hafızası\]", re.IGNORECASE)
_SONUC_RULE_BLOCK_RE = re.compile(r"\[Hafıza & Sonuç Kuralı\][\s\S]*$", re.IGNORECASE)
_KATEGORI_TAG_RE = re.compile(r"\[\s*KATEGOR(?:İ|I|ILER|İLER)\s*:\s*([^\]]+)\]", re.IGNORECASE)
_SONUC_TAG_RE = re.compile(
    r"\[\s*(?:SONUC_NOTU|SONUÇ_NOTU|CONTEXT_HAFIZA|HAFIZA_NOTU)\s*:\s*([^\]]+)\]",
    re.IGNORECASE,
)


def extract_emir_numbers(task: str) -> list[int]:
    """Görev metnindeki `emirN` referanslarını sırasını koruyarak tekilleştirilmiş olarak döndürür."""
    if not task or task.lstrip().startswith("[Önceki emir"):
        return []
    nums: list[int] = []
    seen: set[int] = set()
    for m in EMIR_REF_RE.finditer(task):
        try:
            n = int(m.group(1))
        except ValueError:
            continue
        if n not in seen:
            seen.add(n)
            nums.append(n)
    return nums


def find_emir_by_no(no: int) -> tuple[dict[str, Any] | None, Path | None]:
    """Verilen emir numarasına ait web_jobs meta sözlüğünü ve log yolunu bulur."""
    if not WEB_JOBS_DIR.exists():
        return None, None

    # 1. Hızlı arama: emir_seq.json içindeki job_id -> no eşleşmesi
    if EMIR_SEQ_FILE.exists():
        try:
            seq_data = json.loads(EMIR_SEQ_FILE.read_text(encoding="utf-8"))
            if isinstance(seq_data, dict):
                assigned = seq_data.get("assigned")
                if isinstance(assigned, dict):
                    for jid, assigned_no in assigned.items():
                        if assigned_no == no:
                            safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(jid))
                            meta_path = WEB_JOBS_DIR / f"{safe_id}.json"
                            if meta_path.exists():
                                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                                if isinstance(meta, dict):
                                    meta.setdefault("no", no)
                                    return meta, WEB_JOBS_DIR / f"{safe_id}.log"
        except (OSError, ValueError):
            pass

    # 2. Yedek arama: tüm meta dosyalarını tara
    for meta_path in WEB_JOBS_DIR.glob("*.json"):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(meta, dict) and meta.get("no") == no:
            return meta, WEB_JOBS_DIR / f"{meta_path.stem}.log"

    return None, None


def find_category_memory_line_for_emir(no: int, cwd: Path | None = None) -> str | None:
    """Verilen emir numarasının kategori hafızalarındaki (`<kategori>_context_hafiza.md`)
    tek satırlık kayıt çıktısını (`- [GG.AA SS:DD] emirN [kategoriler]: ... → Sonuç: ...`) döndürür.
    """
    pat = re.compile(rf"^- \[[^\]]+\]\s*emir\s*{no}\b", re.IGNORECASE)
    for cat in CATEGORY_NAMES:
        p = category_memory_path(cat, cwd=cwd)
        if not p.exists():
            continue
        try:
            entries = _parse_category_entries(p.read_text(encoding="utf-8"))
        except OSError:
            continue
        for ln in reversed(entries):
            if pat.search(ln):
                return ln
    return None


def build_emir_context_block(task: str, allowed_user_id: int | None = None) -> str:
    """Görevdeki `emirN` referansları için yürütücüye eklenecek bağlam bloğunu üretir.

    4000 karakterlik ham log okumak yerine doğrudan kategori hafızasındaki (`context_hafiza/*_context_hafiza.md`)
    tek satırlık sonuç çıktısını döndürür.
    allowed_user_id verilirse (ör. Odoo scope) yalnızca o kullanıcıya ait emirler dahil edilir.
    """
    nums = extract_emir_numbers(task)
    if not nums:
        return ""

    blocks: list[str] = []

    for no in nums:
        meta, _ = find_emir_by_no(no)
        if allowed_user_id is not None:
            if meta is None:
                blocks.append(f"[Önceki emir{no}: emir{no} bulunamadı]")
                continue
            if meta.get("user_id") != allowed_user_id:
                blocks.append(f"[Önceki emir{no}: bu emre erişim yetkiniz yok]")
                continue

        cat_line = find_category_memory_line_for_emir(no)
        if cat_line:
            blocks.append(f"[Önceki emir{no}: {cat_line.lstrip('- ').strip()}]")
            continue

        if meta is None:
            blocks.append(f"[Önceki emir{no}: emir{no} bulunamadı]")
            continue

        prev_task = " ".join(_strip_task_boilerplate(str(meta.get("task") or "")).split())
        if len(prev_task) > 85:
            prev_task = prev_task[:84].rstrip() + "…"
        status = str(meta.get("status") or "unknown")
        cats = meta.get("categories") or classify_task_categories(prev_task, inherit_refs=False)
        cats_str = ", ".join(cats)
        blocks.append(f"[Önceki emir{no}: emir{no} [{cats_str}]: {prev_task} → Sonuç: Durum: {status}]")

    return "\n".join(blocks)


def resolve_emir_refs(task: str, allowed_user_id: int | None = None) -> str:
    """Görev metninde `emirN` referansı varsa ilgili geçmiş emir bağlamını başa ekler."""
    if not task or task.lstrip().startswith("[Önceki emir"):
        return task
    ctx_block = build_emir_context_block(task, allowed_user_id=allowed_user_id)
    if not ctx_block:
        return task
    return f"{ctx_block}\n\n{task}"


def scan_project_files(cwd: Path) -> dict[str, dict[str, Any]]:
    """
    Çalışma klasöründeki proje dosyalarını tarar.
    Git'e hiç dokunmadan dosya boyutları, mtime ve md5 hash haritası üretir.
    """
    files_map: dict[str, dict[str, Any]] = {}
    count = 0

    for root, dirs, files in os.walk(cwd):
        rel_root = os.path.relpath(root, cwd)
        depth = 0 if rel_root == "." else rel_root.count(os.sep) + 1
        if depth >= MAX_SCAN_DEPTH:
            dirs.clear()
            continue

        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in IGNORE_DIRS]

        for file_name in files:
            if file_name in IGNORE_FILES or file_name.startswith("."):
                continue

            ext = os.path.splitext(file_name)[1].lower()
            if ext in IGNORE_EXTENSIONS:
                continue

            full_path = os.path.join(root, file_name)
            rel_path = os.path.relpath(full_path, cwd)
            try:
                stat = os.stat(full_path)
                size = stat.st_size
                mtime = stat.st_mtime

                # 2 MB altı dosyalar için hızlı md5 hash, büyük dosyalar için boyut+mtime imzası
                if size <= 2 * 1024 * 1024:
                    try:
                        with open(full_path, "rb") as f:
                            file_hash = hashlib.md5(f.read(), usedforsecurity=False).hexdigest()
                    except Exception:
                        file_hash = f"{size}_{int(mtime)}"
                else:
                    file_hash = f"{size}_{int(mtime)}"

                files_map[rel_path] = {
                    "mtime": mtime,
                    "size": size,
                    "hash": file_hash,
                }
                count += 1
                if count >= MAX_FILES_TO_SCAN:
                    break
            except Exception:
                continue

        if count >= MAX_FILES_TO_SCAN:
            break

    return files_map


def detect_file_changes(
    old_files: dict[str, dict[str, Any]],
    current_files: dict[str, dict[str, Any]],
) -> dict[str, list[str]]:
    """Eski ve yeni dosya haritalarını karşılaştırarak eklenen, değişen ve silinenleri bulur."""
    old_set = set(old_files.keys())
    curr_set = set(current_files.keys())

    added = sorted(curr_set - old_set)
    deleted = sorted(old_set - curr_set)
    modified: list[str] = []

    for path in sorted(curr_set & old_set):
        old_info = old_files[path]
        curr_info = current_files[path]
        if old_info.get("hash") != curr_info.get("hash") or old_info.get("size") != curr_info.get("size"):
            modified.append(path)

    return {
        "added": added,
        "modified": modified,
        "deleted": deleted,
    }


def get_recently_modified_files(
    files_map: dict[str, dict[str, Any]],
    within_hours: float = 24.0,
) -> list[tuple[str, float, int]]:
    """Son X saat içinde değiştirilmiş dosyaları zaman sırasına göre döndürür."""
    now = datetime.datetime.now().timestamp()
    threshold = now - (within_hours * 3600)
    recent = []
    for path, info in files_map.items():
        mtime = info.get("mtime", 0.0)
        if mtime >= threshold:
            recent.append((path, mtime, info.get("size", 0)))
    recent.sort(key=lambda x: x[1], reverse=True)
    return recent


def build_project_tree(cwd: Path, max_entries: int = 14) -> str:
    """Projenin üst seviye klasör ve önemli dosyalarından oluşan hafif ASCII ağaç görünümü üretir."""
    lines: list[str] = []
    try:
        entries = sorted(
            [
                p for p in cwd.iterdir()
                if not p.name.startswith(".") and p.name not in IGNORE_DIRS
            ],
            key=lambda x: (not x.is_dir(), x.name.lower()),
        )
    except Exception:
        return "(dizin okunamadı)"

    shown = entries[:max_entries]
    for idx, item in enumerate(shown):
        is_last = idx == len(shown) - 1 and len(entries) <= max_entries
        prefix = "└── " if is_last else "├── "
        suffix = "/" if item.is_dir() else ""
        lines.append(f"{prefix}{item.name}{suffix}")

    if len(entries) > max_entries:
        lines.append(f"└── ... ({len(entries) - max_entries} ek öğe)")

    return "\n".join(lines) if lines else "(boş proje dizini)"


def trim_user_notes(notes: str, max_notes: int = MAX_USER_NOTES) -> str:
    """Kullanıcı/ajan notlarındaki tarihli emir/not kayıtlarını sınırlar (eski kayıtları kırpar)."""
    if not notes or not notes.strip():
        return notes
    entries: list[str] = []
    for line in notes.strip().splitlines():
        if line.startswith("- "):
            entries.append(line)
        elif entries:
            entries[-1] += "\n" + line
        else:
            entries.append(line)
    header_entries = [e for e in entries if not e.startswith("- [")]
    dated_entries = [e for e in entries if e.startswith("- [")]
    if len(dated_entries) > max_notes:
        dated_entries = dated_entries[-max_notes:]
    return "\n".join(header_entries + dated_entries)


def extract_user_notes(content: str) -> str:
    """Mevcut .jrc_context.md dosyasındaki kullanıcı ve ajan notlarını ayıklar."""
    if USER_NOTES_START in content and USER_NOTES_END in content:
        start_idx = content.find(USER_NOTES_START) + len(USER_NOTES_START)
        end_idx = content.find(USER_NOTES_END)
        notes = content[start_idx:end_idx].strip()
        return trim_user_notes(notes)
    return ""


def load_state(cwd: Path) -> dict[str, Any]:
    """Çalışma klasöründeki .jrc_state.json dosyasını okur."""
    state_file = cwd / STATE_FILENAME
    if state_file.exists():
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            pass

    return {
        "version": "1.0",
        "project_name": cwd.name,
        "created_at": datetime.datetime.now().isoformat(),
        "last_updated": datetime.datetime.now().isoformat(),
        "task_history": [],
        "file_snapshot": {},
        "recent_changes": {"added": [], "modified": [], "deleted": []},
    }


def save_state(cwd: Path, state: dict[str, Any]) -> None:
    """Çalışma klasöründeki .jrc_state.json dosyasını yazar."""
    state_file = cwd / STATE_FILENAME
    state["last_updated"] = datetime.datetime.now().isoformat()
    try:
        tmp_file = state_file.with_suffix(".tmp")
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        tmp_file.replace(state_file)
    except Exception:
        pass


def detect_tech_stack(cwd: Path) -> list[str]:
    """Git komutlarına başvurmadan proje dizinindeki teknoloji yığınını tespit eder."""
    stack = []
    markers = [
        ("package.json", "node/js"),
        ("pyproject.toml", "python"),
        ("requirements.txt", "python"),
        ("Cargo.toml", "rust"),
        ("go.mod", "go"),
        ("pom.xml", "java/maven"),
        ("build.gradle", "java/gradle"),
        ("composer.json", "php"),
        ("docker-compose.yml", "docker"),
        ("Dockerfile", "docker"),
        ("odoo.conf", "odoo"),
    ]
    for name, label in markers:
        if (cwd / name).exists() and label not in stack:
            stack.append(label)
    return stack if stack else ["genel"]


def generate_context_markdown(
    cwd: Path,
    state: dict[str, Any],
    current_files: dict[str, dict[str, Any]],
    user_notes: str,
) -> str:
    """Git'e ihtiyaç duymayan, Claude Code ve Antigravity için temiz .jrc_context.md üretir."""
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    project_name = cwd.name
    stack_list = detect_tech_stack(cwd)
    stack_str = ", ".join(f"`{s}`" for s in stack_list)

    # Son görevler tablosu
    task_history = state.get("task_history", [])[:MAX_HISTORY_ENTRIES]
    if task_history:
        history_rows = []
        for t in task_history:
            raw_no = t.get("no")
            if isinstance(raw_no, int) and raw_no > 0:
                no_str = f"`emir{raw_no}`"
            elif isinstance(raw_no, str) and raw_no.strip():
                no_str = raw_no.strip()
            else:
                no_str = "-"
            timestamp = t.get("timestamp", "-")
            tool_name = t.get("tool", "-")
            model_name = t.get("model", "-")
            effort = t.get("effort", "-")
            raw_task = t.get("task", "").replace("\n", " ").replace("|", "/")
            short_task = (raw_task[:65] + "…") if len(raw_task) > 65 else raw_task
            history_rows.append(
                f"| {no_str} | {timestamp} | `{tool_name}` ({model_name}) | `{effort}` | {short_task} |"
            )
        history_table = (
            "| # | Zaman | Araç & Model | Efor | Görev / Prompt |\n"
            "| :--- | :--- | :--- | :--- | :--- |\n" + "\n".join(history_rows)
        )
    else:
        history_table = "_Henüz kayıtlı görev geçmişi yok._"

    # Değişiklikler ve dosya durumu
    changes = state.get("recent_changes", {"added": [], "modified": [], "deleted": []})
    added = changes.get("added", [])
    modified = changes.get("modified", [])
    deleted = changes.get("deleted", [])

    changes_md_parts = []
    if modified:
        changes_md_parts.append(f"- **Değiştirilen Dosyalar ({len(modified)})**: " + ", ".join(f"`{p}`" for p in modified[:10]))
    if added:
        changes_md_parts.append(f"- **Yeni Eklenen Dosyalar ({len(added)})**: " + ", ".join(f"`{p}`" for p in added[:10]))
    if deleted:
        changes_md_parts.append(f"- **Silinen Dosyalar ({len(deleted)})**: " + ", ".join(f"`{p}`" for p in deleted[:10]))

    if not changes_md_parts:
        # Değişiklik listesi boşsa son 24 saatte değişen dosyaları listele
        recent_m = get_recently_modified_files(current_files, within_hours=24.0)
        if recent_m:
            items = [f"`{p[0]}`" for p in recent_m[:8]]
            changes_md = "- **Son 24 Saatte Değişenler**: " + ", ".join(items)
        else:
            changes_md = "- _Tüm dosyalar güncel, bekleyen değişiklik yok._"
    else:
        changes_md = "\n".join(changes_md_parts)

    total_files = len(current_files)
    tree_str = build_project_tree(cwd)

    notes_body = user_notes.strip() if user_notes.strip() else (
        "- Bu alana kullanıcı veya ajanlar (Claude Code / Antigravity) kalıcı mimari kararları, "
        "proje kurallarını veya yapılacakları not düşebilir. Otomatik güncellemelerde bu bölüm aynen korunur."
    )

    last_agent_info = ""
    if task_history:
        latest = task_history[0]
        last_agent_info = f"- **Son Çalışan Ajan**: `{latest.get('tool', '-')}` ({latest.get('model', '-')}) · efor: `{latest.get('effort', '-')}`\n"

    md = f"""# 🧠 JRC Ortak Hafıza & Proje Bağlamı (`.jrc_context.md`)
> **Otomatik Yönetilen Katman**: Bu dosya Jev Router (`jroute` / `jrc`) tarafından saf Python ile yönetilir.
> **Git Bağımsız**: Projede Git kullanılmamaktadır. **Claude Code** ve **Antigravity (agy)** bu hafıza dosyasını ortak bağlam olarak kullanır.
> **Maliyet**: Sıfır cloud token (yerel dosya tabanlı).

---

## 📌 Proje Özeti
- **Proje Adı**: `{project_name}`
- **Dizin**: `{cwd}`
- **Teknoloji Yığını**: {stack_str}
- **Kayıtlı Dosya Sayısı**: {total_files} adet
- **Son Hafıza Güncellemesi**: {now_str}
{last_agent_info}
---

## 🕒 Son Görevler & Ajan Geçmişi
{history_table}

---

## 📁 Dosya Durumu & Son Değişiklikler (Git-free)
{changes_md}

---

## 🏗️ Proje Mimarisi & Önemli Dosyalar
```text
{tree_str}
```

---

## 📝 Ortak Notlar & Mimari Kararlar (Kalıcı Alan)
{USER_NOTES_START}
{notes_body}
{USER_NOTES_END}
"""
    return md


def sync_workspace_memory(
    cwd: Path,
    new_task_entry: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], Path]:
    """
    Çalışma klasöründeki hafızayı senkronize eder:
    1. Mevcut dosya haritasını tarar (Git kullanmadan).
    2. Önceki durumla karşılaştırıp dosya değişikliklerini bulur.
    3. Varsa yeni görevi görev geçmişine ekler.
    4. .jrc_context.md içerisindeki kullanıcı notlarını korur.
    5. .jrc_context.md ve .jrc_state.json dosyalarını atomik olarak günceller.
    """
    context_path = cwd / CONTEXT_FILENAME
    state = load_state(cwd)

    current_files = scan_project_files(cwd)
    old_files = state.get("file_snapshot", {})

    changes = detect_file_changes(old_files, current_files)

    if new_task_entry:
        history = state.get("task_history", [])
        history.insert(0, new_task_entry)
        state["task_history"] = history[:MAX_HISTORY_ENTRIES]
        state["last_agent"] = new_task_entry.get("tool", "")
        state["last_model"] = new_task_entry.get("model", "")

    state["recent_changes"] = changes
    state["file_snapshot"] = current_files

    # Kullanıcı notlarını mevcut .jrc_context.md dosyasından oku
    user_notes = ""
    if context_path.exists():
        try:
            with open(context_path, "r", encoding="utf-8") as f:
                user_notes = extract_user_notes(f.read())
        except Exception:
            user_notes = ""

    md_content = generate_context_markdown(
        cwd=cwd,
        state=state,
        current_files=current_files,
        user_notes=user_notes,
    )

    # .jrc_context.md dosyasını yaz
    try:
        tmp_ctx = context_path.with_suffix(".tmp")
        with open(tmp_ctx, "w", encoding="utf-8") as f:
            f.write(md_content)
        tmp_ctx.replace(context_path)
    except Exception as e:
        sys.stderr.write(f"Hafıza dosyası yazılamadı: {e}\n")

    save_state(cwd, state)
    return state, context_path


def record_task_and_sync(
    cwd: Path,
    task: str,
    decision: dict[str, Any],
    no: int | None = None,
) -> Path:
    """Görev çalıştırma öncesinde görevi hafızaya ekler ve dosyayı günceller."""
    now_str = datetime.datetime.now().strftime("%d.%m %H:%M")
    entry: dict[str, Any] = {
        "timestamp": now_str,
        "tool": decision.get("tool", "unknown"),
        "model": decision.get("model", "unknown"),
        "effort": decision.get("effort", "medium"),
        "task": task.strip(),
    }
    if no is not None:
        entry["no"] = int(no)
    _, context_path = sync_workspace_memory(cwd, new_task_entry=entry)
    return context_path


def get_workspace_memory_summary(cwd: Path) -> dict[str, Any]:
    """
    Router ve konsol başlığı için hızlı hafıza özeti üretir (sıfır gecikme, salt-okunur).
    """
    context_path = cwd / CONTEXT_FILENAME
    state_path = cwd / STATE_FILENAME

    if not context_path.exists() and not state_path.exists():
        return {
            "has_memory": False,
            "task_count": 0,
            "recent_tasks": [],
            "modified_count": 0,
            "recent_modified_files": [],
            "last_agent": "",
            "last_updated": "",
        }

    state = load_state(cwd)
    history = state.get("task_history", [])
    changes = state.get("recent_changes", {})

    modified_count = (
        len(changes.get("modified", []))
        + len(changes.get("added", []))
        + len(changes.get("deleted", []))
    )

    recent_tasks = [t.get("task", "") for t in history[:3]]

    return {
        "has_memory": True,
        "task_count": len(history),
        "recent_tasks": recent_tasks,
        "modified_count": modified_count,
        "recent_modified_files": changes.get("modified", [])[:5],
        "last_agent": state.get("last_agent", ""),
        "last_updated": state.get("last_updated", ""),
    }


def append_user_note(cwd: Path, note_text: str, timestamp: str | None = None, emir_no: int | None = None) -> bool:
    """Kullanıcının veya ajanın hafıza dosyasına kalıcı not eklemesini sağlar."""
    context_path = cwd / CONTEXT_FILENAME
    if not context_path.exists():
        sync_workspace_memory(cwd)

    try:
        with open(context_path, "r", encoding="utf-8") as f:
            content = f.read()

        current_notes = extract_user_notes(content)
        today = timestamp or datetime.datetime.now().strftime("%d.%m %H:%M")
        clean_note = " ".join(note_text.strip().split())
        if clean_note.startswith("- ["):
            new_note_line = clean_note
        else:
            new_note_line = f"- [{today}] {clean_note}"

        if current_notes:
            lines = current_notes.splitlines()
            if emir_no is not None:
                pat = re.compile(rf"^- \[[^\]]+\]\s*emir\s*{emir_no}\b", re.IGNORECASE)
                replaced = False
                for i in range(len(lines) - 1, max(-1, len(lines) - 25), -1):
                    if pat.search(lines[i]):
                        lines[i] = new_note_line
                        replaced = True
                        break
                if not replaced:
                    lines.append(new_note_line)
                updated_notes = trim_user_notes("\n".join(lines))
            else:
                if lines and lines[-1].strip() == new_note_line.strip():
                    updated_notes = current_notes
                else:
                    updated_notes = trim_user_notes(current_notes + "\n" + new_note_line)
        else:
            updated_notes = new_note_line

        state = load_state(cwd)
        current_files = state.get("file_snapshot", {})
        if not current_files:
            current_files = scan_project_files(cwd)

        new_md = generate_context_markdown(cwd, state, current_files, updated_notes)
        with open(context_path, "w", encoding="utf-8") as f:
            f.write(new_md)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Kategori Hafızası Sistemi (<kategoriismi>_context_hafiza)
# ---------------------------------------------------------------------------

def category_memory_dir(cwd: Path | None = None) -> Path:
    """Kategori hafıza dosyalarının bulunduğu klasörü döndürür (/home/efe/Desktop/jev/context_hafiza)."""
    if cwd is not None:
        cand = Path(cwd).resolve() / CATEGORY_MEMORY_DIR_NAME
        if cand.exists() and cand.is_dir():
            return cand
    return ROOT_DIR / CATEGORY_MEMORY_DIR_NAME


def category_memory_path(category: str, cwd: Path | None = None) -> Path:
    """`<kategoriismi>_context_hafiza.md` dosyasının tam yolunu döndürür."""
    safe = re.sub(r"[^a-z0-9_]", "", category.strip().lower().replace("_context_hafiza", ""))
    if safe not in CATEGORY_DESC_MAP:
        safe = "jev_jrc"
    return category_memory_dir(cwd) / f"{safe}_context_hafiza.md"


def normalize_category_name(raw: str) -> str | None:
    """Ham kategori adını bilinen 17 kategoriden birine eşler."""
    s = raw.strip().lower()
    s = re.sub(r"(_context_hafiza|\.md|\.json)$", "", s)
    s = re.sub(r"[^a-z0-9_]", "", s)
    aliases = {
        "jrc": "jev_jrc",
        "jev": "jev_jrc",
        "jroute": "jev_jrc",
        "kaniskarum": "gezegengrup",
        "b2b": "gezegengrup",
        "krender": "kayserimimar",
        "render": "kayserimimar",
        "peri": "peribot",
        "teleperi": "peribot",
        "radyo": "gezegenradyo",
        "kea": "keabilgisayar",
        "web": "webler",
        "sosyal": "sosyalmedya",
        "instagram": "sosyalmedya",
        "facebook": "sosyalmedya",
        "eretnaty": "eretnatrendyolsiparisleri",
        "earsiv": "vega",
        "setenaycollection": "setenayscollection",
        "setenay": "setenayscollection",
        "opusqwen": "opusqwen3",
        "qwen3": "opusqwen3",
        "tt": "tiktok",
        "tiktoklive": "tiktok",
    }
    s = aliases.get(s, s)
    return s if s in CATEGORY_DESC_MAP else None


def _strip_task_boilerplate(text: str) -> str:
    """Görev metninden otomatik eklenen kural/hafıza bloklarını temizler."""
    if not text:
        return ""
    s = _CAT_CTX_BLOCK_RE.sub("", text)
    s = _SONUC_RULE_BLOCK_RE.sub("", s)
    s = _PERIBOT_RULE_RE.sub("", s)
    s = re.sub(r"\[Hafıza:\s*\.jrc_context\.md\]\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\[Önceki emir\d+:[\s\S]*?\[/Önceki emir\d+\]", "", s)
    s = re.sub(r"^\[Önceki emir\d+:[^\n]*\]\s*", "", s, flags=re.MULTILINE)
    return s.strip()


def classify_task_categories(
    task: str,
    *,
    etiket: str = "",
    scope: str = "",
    source: str = "",
    extra_text: str = "",
    cwd: Path | None = None,
    inherit_refs: bool = True,
) -> list[str]:
    """Bir emrin hangi kategori(ler)e ait olduğunu çoklu-etiket destekli olarak tespit eder."""
    clean_task = _strip_task_boilerplate(task)
    if re.search(r"kategoriismi_context_hafiza|geçmiş\s+emirlerin\s+uygun\s+şekilde\s+kategorize", clean_task, re.IGNORECASE):
        return ["jev_jrc"]
    src = source if source != "jrc_web" else ""
    primary = " ".join(x for x in (clean_task, etiket, scope, src) if x)

    matched: list[str] = []
    for cat, pat in _CATEGORY_COMPILED:
        if pat.search(primary):
            matched.append(cat)

    if not matched and extra_text:
        clean_extra = _strip_task_boilerplate(extra_text)
        for cat, pat in _CATEGORY_COMPILED:
            if pat.search(clean_extra):
                matched.append(cat)

    if cwd is not None:
        cwd_str = str(cwd)
        if "eretna_bizimhesap" in cwd_str:
            for c in ("eretna", "odoo"):
                if c not in matched:
                    matched.append(c)

    if inherit_refs:
        for ref_no in extract_emir_numbers(clean_task):
            meta, _ = find_emir_by_no(ref_no)
            if isinstance(meta, dict):
                ref_cats = meta.get("categories")
                if not isinstance(ref_cats, list) or not ref_cats:
                    ref_cats = classify_task_categories(
                        str(meta.get("task") or ""),
                        etiket=str(meta.get("etiket") or ""),
                        scope=str(meta.get("scope") or ""),
                        source=str(meta.get("source") or ""),
                        inherit_refs=False,
                    )
                for rc in ref_cats:
                    norm = normalize_category_name(str(rc))
                    if norm and norm not in matched:
                        matched.append(norm)

    if not matched:
        matched.append("jev_jrc")

    return matched


def condense_result_line(text: str, max_len: int = 380) -> str:
    """Sonuç metnini detaysız, tek satırlık kısa sonuç notuna dönüştürür."""
    if not text:
        return "Tamamlandı."
    m = _SONUC_TAG_RE.search(text)
    if m and m.group(1).strip():
        raw = m.group(1).strip()
    else:
        lines = []
        for ln in text.splitlines():
            s = ln.strip()
            if not s:
                continue
            if _KATEGORI_TAG_RE.match(s) or _SONUC_TAG_RE.match(s):
                continue
            if s.startswith(("```", "~~~", "⚡ Jev", "├─", "└─", "🎬 Yönetici", "✓ Ajan oturumu", "🔧", "▶", "💬")):
                continue
            lines.append(s)
        raw = " ".join(lines[:2]) if lines else text
    raw = re.sub(r"\[([^\]]+)\]\((?:file://|https?://|/)[^)]+\)", r"\1", raw)
    raw = re.sub(r"[`*_]+", "", raw)
    raw = " ".join(raw.split()).strip(" -•:")
    if len(raw) > max_len:
        cut = raw[: max_len - 1]
        last_space = cut.rfind(" ")
        if last_space > max_len // 2:
            cut = cut[:last_space]
        raw = cut.rstrip(" ,;:-") + "…"
    return raw or "Tamamlandı."


def extract_agent_category_and_note(raw_text: str) -> tuple[list[str], str]:
    """Ajan çıktısındaki `[KATEGORI: ...]` ve `[SONUC_NOTU: ...]` etiketlerini ayıklar."""
    if not raw_text:
        return [], ""
    cats: list[str] = []
    for m in _KATEGORI_TAG_RE.finditer(raw_text):
        for part in re.split(r"[,;/|\s]+", m.group(1).strip()):
            norm = normalize_category_name(part)
            if norm and norm not in cats:
                cats.append(norm)
    note = ""
    m_note = _SONUC_TAG_RE.search(raw_text)
    if m_note and m_note.group(1).strip():
        note = condense_result_line(m_note.group(1).strip(), max_len=400)
    return cats, note


def _parse_category_entries(content: str) -> list[str]:
    """`<kategoriismi>_context_hafiza.md` içindeki `- [` ile başlayan kayıt satırlarını döndürür."""
    body = content
    if CATEGORY_NOTES_START in content and CATEGORY_NOTES_END in content:
        s = content.find(CATEGORY_NOTES_START) + len(CATEGORY_NOTES_START)
        e = content.find(CATEGORY_NOTES_END)
        body = content[s:e]
    return [ln.strip() for ln in body.splitlines() if ln.strip().startswith("- [")]


def _render_category_markdown(category: str, entries: list[str]) -> str:
    """`<kategoriismi>_context_hafiza.md` dosyasının tam markdown içeriğini üretir."""
    desc = CATEGORY_DESC_MAP.get(category, category)
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    body = "\n".join(entries) if entries else "- [00.00 00:00] Henüz kayıt yok."
    return (
        f"# 🧠 Kategori Hafızası: `{category}_context_hafiza`\n"
        f"> **Kategori**: `{category}` — {desc}\n"
        f"> **Toplam Kayıt**: {len(entries)} emir/sonuç notu (kronolojik sıra, son 5 emir en altta)\n"
        f"> **Son Güncelleme**: {now_str}\n\n"
        f"{CATEGORY_NOTES_START}\n"
        f"{body}\n"
        f"{CATEGORY_NOTES_END}\n"
    )


def get_category_last_orders(
    category: str,
    limit: int = CATEGORY_LAST_N,
    cwd: Path | None = None,
) -> list[str]:
    """Seçilen `<kategoriismi>_context_hafiza.md` içindeki son N (varsayılan 5) emri döndürür."""
    norm = normalize_category_name(category) or "jev_jrc"
    p = category_memory_path(norm, cwd=cwd)
    if not p.exists():
        return []
    try:
        entries = _parse_category_entries(p.read_text(encoding="utf-8"))
        return entries[-limit:] if limit > 0 else entries
    except OSError:
        return []


def get_category_rules(
    category: str,
    cwd: Path | None = None,
) -> str:
    """Seçilen kategori için `context_hafiza/yoneticiler/<kategori>_yonetici.md`
    kural dosyasının içeriğini döndürür. Dosya yoksa veya boşsa boş dize döner.
    """
    norm = normalize_category_name(category)
    if not norm:
        return ""
    rules_dir = (category_memory_dir(cwd) / "yoneticiler") if cwd is not None else CATEGORY_RULES_DIR
    p = rules_dir / f"{norm}_yonetici.md"
    if not p.exists():
        return ""
    try:
        return p.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def build_category_context_block(
    task: str,
    categories: list[str] | None = None,
    limit: int = CATEGORY_LAST_N,
    cwd: Path | None = None,
) -> tuple[list[str], str]:
    """Emrin ait olduğu kategori(ler)i belirler ve her birinin yönetici kuralları ile
    `<kategori>_context_hafiza` dosyasındaki son 5 emri içeren bağlam bloğunu döndürür.
    """
    cats = [
        c for c in (normalize_category_name(x) for x in (categories or [])) if c
    ] or classify_task_categories(task, cwd=cwd)

    cat_labels = ", ".join(f"{c}_context_hafiza" for c in cats)
    sections: list[str] = [f"[Kategori Hafızası: {cat_labels} (Son {limit} Emir)]"]
    for c in cats:
        rules = get_category_rules(c, cwd=cwd)
        if rules:
            sections.append(f"[{c} Yönetici Kuralları]:")
            sections.append(rules)
        last_orders = get_category_last_orders(c, limit=limit, cwd=cwd)
        sections.append(f"[{c}_context_hafiza — Son {len(last_orders)} Emir]:")
        if last_orders:
            sections.extend(last_orders)
        else:
            sections.append("- (Bu kategoride henüz geçmiş emir kaydı yok)")
    sections.append("[/Kategori Hafızası]")
    return cats, "\n".join(sections)


def append_category_note(
    category: str,
    note_line: str,
    cwd: Path | None = None,
    timestamp: str | None = None,
    emir_no: int | None = None,
) -> bool:
    """Seçilen `<kategoriismi>_context_hafiza.md` dosyasına tek satırlık sonuç notu ekler."""
    norm = normalize_category_name(category)
    if not norm:
        return False
    mem_dir = category_memory_dir(cwd)
    mem_dir.mkdir(parents=True, exist_ok=True)
    p = category_memory_path(norm, cwd=cwd)

    entries: list[str] = []
    if p.exists():
        try:
            entries = _parse_category_entries(p.read_text(encoding="utf-8"))
        except OSError:
            entries = []

    today = timestamp or datetime.datetime.now().strftime("%d.%m %H:%M")
    clean = " ".join(note_line.strip().split())
    if clean.startswith("- ["):
        formatted = clean
    else:
        formatted = f"- [{today}] {clean}"

    if emir_no is not None:
        pat = re.compile(rf"^- \[[^\]]+\]\s*emir\s*{emir_no}\b", re.IGNORECASE)
        replaced = False
        for i in range(len(entries) - 1, max(-1, len(entries) - 30), -1):
            if pat.search(entries[i]):
                entries[i] = formatted
                replaced = True
                break
        if not replaced:
            entries.append(formatted)
    else:
        if not (entries and entries[-1].strip() == formatted.strip()):
            entries.append(formatted)

    md = _render_category_markdown(norm, entries)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(md, encoding="utf-8")
    tmp.replace(p)
    return True


def record_order_result(
    cwd: Path,
    task: str,
    result_text: str = "",
    categories: list[str] | None = None,
    no: int | None = None,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Emir tamamlandığında detaysız, kısa sonuç notunu hem ana `.jrc_context.md` (`context_hafiza`)
    hem de ilgili tüm `<kategoriismi>_context_hafiza.md` dosyalarına yazar.
    """
    agent_cats, agent_note = extract_agent_category_and_note(result_text)
    base_cats = [
        c for c in (normalize_category_name(x) for x in (categories or [])) if c
    ] or classify_task_categories(task, cwd=cwd)

    final_cats: list[str] = []
    for c in (*agent_cats, *base_cats):
        if c and c not in final_cats:
            final_cats.append(c)
    if not final_cats:
        final_cats = ["jev_jrc"]

    short_result = agent_note or condense_result_line(result_text, max_len=360)
    clean_task = " ".join(_strip_task_boilerplate(task).split())
    if len(clean_task) > 85:
        clean_task = clean_task[:84].rstrip() + "…"

    cats_str = ", ".join(final_cats)
    if no is not None:
        note_body = f"emir{no} [{cats_str}]: {clean_task} → Sonuç: {short_result}"
    else:
        note_body = f"[{cats_str}]: {clean_task} → Sonuç: {short_result}"

    ts = timestamp or datetime.datetime.now().strftime("%d.%m %H:%M")
    append_user_note(cwd, note_body, timestamp=ts, emir_no=no)
    for cat in final_cats:
        append_category_note(cat, note_body, cwd=cwd, timestamp=ts, emir_no=no)

    return {
        "no": no,
        "categories": final_cats,
        "note": f"- [{ts}] {note_body}",
    }


def rebuild_category_memories(cwd: Path | None = None) -> dict[str, Any]:
    """Tüm geçmiş emirleri (`~/.cache/jroute/web_jobs/*.json`) ve geçmiş `.jrc_context.md*`
    notlarını tarayıp çoklu-etiket destekli olarak 17 kategoriye sınıflandırır ve
    `context_hafiza/<kategoriismi>_context_hafiza.md` dosyalarını kronolojik olarak oluşturur.
    """
    target_cwd = Path(cwd or ROOT_DIR).resolve()
    mem_dir = category_memory_dir(target_cwd)
    mem_dir.mkdir(parents=True, exist_ok=True)

    note_in_log_re = re.compile(r"✓ \.jrc_context\.md notu:\s*(.+)")

    # 1. Tüm .jrc_context.md ve yedeklerindeki benzersiz tarihli notları oku
    note_files = [
        ROOT_DIR / ".jrc_context.md.bak-20261125km6wdkfvu7",
        ROOT_DIR / ".jrc_context.md.bak-20261126kmujnnvvlq",
        ROOT_DIR / ".jrc_context.md.bak-20261130",
        ROOT_DIR / ".jrc_context.md",
        ROOT_DIR / "projeler" / ".jrc_context.md",
        ROOT_DIR / "projeler" / "odoo" / "addons" / "eretna_bizimhesap" / ".jrc_context.md",
    ]
    all_ctx_notes: list[str] = []
    seen_notes: set[str] = set()
    for nf in note_files:
        if not nf.exists():
            continue
        try:
            for ln in nf.read_text(encoding="utf-8", errors="replace").splitlines():
                if ln.startswith("- ["):
                    norm_ln = ln.strip()
                    if norm_ln not in seen_notes:
                        seen_notes.add(norm_ln)
                        all_ctx_notes.append(norm_ln)
        except OSError:
            continue

    # 2. web_jobs/*.json dosyalarını ve loglarını oku
    jobs: list[dict[str, Any]] = []
    jobs_by_no: dict[int, dict[str, Any]] = {}
    log_note_to_no: dict[str, int] = {}
    ts_to_no: dict[str, int] = {}

    if WEB_JOBS_DIR.exists():
        for jp in sorted(WEB_JOBS_DIR.glob("*.json")):
            try:
                meta = json.loads(jp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict):
                continue
            if meta.get("status") == "queued":
                continue
            no = meta.get("no")
            log_p = WEB_JOBS_DIR / f"{jp.stem}.log"
            raw_log = ""
            if log_p.exists():
                try:
                    raw_log = log_p.read_bytes().decode("utf-8", errors="replace")
                except OSError:
                    raw_log = ""
            clean_log = ANSI_ESCAPE_RE.sub("", raw_log)
            m_ln = note_in_log_re.search(clean_log)
            log_note = m_ln.group(1).strip() if m_ln else ""

            # JRC banner ve .jrc_context.md okuma satırlarını ayıkla
            body_lines = []
            for ln in clean_log.splitlines():
                s = ln.strip()
                if not s:
                    continue
                if s.startswith(("⚡ Jev", "├─", "└─", "🎬 Yönetici", "✓ Ajan oturumu", "[Hafıza")):
                    continue
                if ".jrc_context.md" in s or ".cache/jroute/reports" in s:
                    continue
                body_lines.append(s)

            meta["_log_note"] = log_note
            meta["_clean_body"] = "\n".join(body_lines)
            jobs.append(meta)
            if isinstance(no, int) and no > 0:
                jobs_by_no[no] = meta
                if log_note:
                    log_note_to_no[log_note[:120]] = no
                fin = str(meta.get("finished_at") or meta.get("created_at") or "")
                if len(fin) >= 16:
                    try:
                        dt_obj = datetime.datetime.strptime(fin[:16], "%Y-%m-%d %H:%M")
                        ts_to_no[dt_obj.strftime("%d.%m %H:%M")] = no
                    except ValueError:
                        pass

    jobs.sort(key=lambda x: (int(x.get("no") or 0), str(x.get("created_at") or "")))

    # 3. Context notlarını emir numaralarıyla eşleştir veya bağımsız not olarak ayır
    emir_ctx_note_map: dict[int, str] = {}
    standalone_notes: list[tuple[str, str, str]] = []  # (sort_key, ts_label, body)

    for idx, n in enumerate(all_ctx_notes):
        m_ts = re.match(r"^- \[([^\]]+)\]\s*(.*)", n)
        ts_label, body = (m_ts.group(1).strip(), m_ts.group(2).strip()) if m_ts else ("00.00 00:00", n)
        matched_no: int | None = None
        if body[:120] in log_note_to_no:
            matched_no = log_note_to_no[body[:120]]
        if matched_no is None:
            m_em = re.match(r"^(?:emir\s*(\d+)\b)", body, re.IGNORECASE)
            if m_em and int(m_em.group(1)) in jobs_by_no:
                matched_no = int(m_em.group(1))
        if matched_no is None and ts_label in ts_to_no:
            matched_no = ts_to_no[ts_label]

        if matched_no is not None:
            emir_ctx_note_map.setdefault(matched_no, body)
        else:
            # Tarih etiketini sıralama anahtarına çevir (GG.AA SS:DD -> 2026-AA-GG SS:DD)
            sort_key = f"2026-11-14 00:00:{idx:04d}"
            m_dt = re.match(r"^(\d{2})\.(\d{2})(?:\s+(\d{2}):(\d{2}))?", ts_label)
            if m_dt:
                dd, mm, hh, mn = m_dt.group(1), m_dt.group(2), m_dt.group(3) or "00", m_dt.group(4) or "00"
                sort_key = f"2026-{mm}-{dd} {hh}:{mn}:00"
            standalone_notes.append((sort_key, ts_label, body))

    # 4. Tüm web_jobs emirlerini sınıflandır (1. geçiş: doğrudan eşleşme, 2. geçiş: emirN referans mirası)
    job_cats_map: dict[int, list[str]] = {}
    for meta in jobs:
        no = int(meta.get("no") or 0)
        task_raw = str(meta.get("task") or "")
        extra_str = " ".join([
            str(meta.get("_log_note") or ""),
            str(emir_ctx_note_map.get(no) or ""),
            str(meta.get("_clean_body") or "")[:6000],
        ])
        cats = classify_task_categories(
            task_raw,
            etiket=str(meta.get("etiket") or ""),
            scope=str(meta.get("scope") or ""),
            source=str(meta.get("source") or ""),
            extra_text=extra_str,
            inherit_refs=False,
        )
        job_cats_map[no] = cats

    for _ in range(2):
        for meta in jobs:
            no = int(meta.get("no") or 0)
            refs = extract_emir_numbers(str(meta.get("task") or ""))
            for r in refs:
                for rc in job_cats_map.get(r, ()):
                    if rc not in job_cats_map[no]:
                        job_cats_map[no].append(rc)

    # 5. Tüm kayıtları (782 emir + bağımsız context notları) birleştir ve kronolojik sırala
    # Kayıt yapısı: (sort_key, order_no_or_0, categories, entry_line, meta_dict)
    unified_records: list[tuple[str, int, list[str], str, dict[str, Any]]] = []

    for meta in jobs:
        no = int(meta.get("no") or 0)
        cats = job_cats_map.get(no) or ["jev_jrc"]
        created_at = str(meta.get("created_at") or meta.get("finished_at") or "2026-11-30 00:00:00")
        ts_short = created_at[8:10] + "." + created_at[5:7] + " " + created_at[11:16] if len(created_at) >= 16 else created_at

        clean_task = " ".join(_strip_task_boilerplate(str(meta.get("task") or "")).split())
        if len(clean_task) > 85:
            clean_task = clean_task[:84].rstrip() + "…"

        raw_note = (
            meta.get("_log_note")
            or emir_ctx_note_map.get(no)
            or ""
        )
        if meta.get("status") == "running":
            raw_note = "Tüm geçmiş emirler ve notlar 15 kategoriye sınıflandırıldı, context_hafiza/<kategori>_context_hafiza.md oluşturuldu, yönetici Argon kapatılıp süreçler argon-medium ve son 5 emir bağlamına geçirildi."
        elif not raw_note:
            body_lines = [
                ln for ln in str(meta.get("_clean_body") or "").splitlines()
                if not ln.startswith(("🔧", "▶", "💬", "✓ Dry-run"))
            ]
            if body_lines:
                raw_note = " ".join(body_lines[-3:])
            elif meta.get("dry_run"):
                raw_note = "Dry-run karar testi tamamlandı."
            else:
                raw_note = f"Durum: {meta.get('status', 'done')} (çıkış={meta.get('exit_code', 0)})."

        short_result = condense_result_line(str(raw_note), max_len=210)
        cats_str = ", ".join(cats)
        entry_line = f"- [{ts_short}] emir{no} [{cats_str}]: {clean_task} → Sonuç: {short_result}"
        unified_records.append((
            created_at,
            no,
            cats,
            entry_line,
            {
                "type": "emir",
                "no": no,
                "id": meta.get("id"),
                "timestamp": ts_short,
                "created_at": created_at,
                "categories": cats,
                "task": clean_task,
                "result": short_result,
            },
        ))

    for s_idx, (sort_key, ts_label, body) in enumerate(standalone_notes, 1):
        cats = classify_task_categories(body, inherit_refs=False)
        for r in extract_emir_numbers(body):
            for rc in job_cats_map.get(r, ()):
                if rc not in cats:
                    cats.append(rc)
        short_note = condense_result_line(body, max_len=230)
        cats_str = ", ".join(cats)
        entry_line = f"- [{ts_label}] not{s_idx} [{cats_str}]: Sonuç: {short_note}"
        unified_records.append((
            sort_key,
            0,
            cats,
            entry_line,
            {
                "type": "ctx_note",
                "note_id": s_idx,
                "timestamp": ts_label,
                "created_at": sort_key,
                "categories": cats,
                "result": short_note,
            },
        ))

    unified_records.sort(key=lambda item: (item[0], item[1]))

    per_category_entries: dict[str, list[str]] = {c: [] for c in CATEGORY_NAMES}
    for _sk, _no, cats, entry_line, _rec in unified_records:
        for c in cats:
            if c in per_category_entries:
                per_category_entries[c].append(entry_line)

    # 6. Her kategori için `<kategoriismi>_context_hafiza.md` dosyasını yaz
    summary_counts: dict[str, int] = {}
    for cat in CATEGORY_NAMES:
        entries = per_category_entries[cat]
        summary_counts[cat] = len(entries)
        p = category_memory_path(cat, cwd=target_cwd)
        md = _render_category_markdown(cat, entries)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(md, encoding="utf-8")
        tmp.replace(p)

    # 7. Yapılandırılmış indeks dosyasını (`context_hafiza/kategoriler_index.json`) yaz
    index_payload = {
        "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "total_categories": len(CATEGORY_NAMES),
        "total_web_jobs": len(jobs),
        "total_ctx_notes_scanned": len(all_ctx_notes),
        "total_standalone_notes": len(standalone_notes),
        "total_unified_records": len(unified_records),
        "categories": {
            cat: {
                "file": f"{CATEGORY_MEMORY_DIR_NAME}/{cat}_context_hafiza.md",
                "description": CATEGORY_DESC_MAP[cat],
                "count": summary_counts[cat],
                "last_5": per_category_entries[cat][-CATEGORY_LAST_N:],
            }
            for cat in CATEGORY_NAMES
        },
    }
    idx_path = mem_dir / CATEGORY_INDEX_FILENAME
    tmp_idx = idx_path.with_suffix(".tmp")
    tmp_idx.write_text(json.dumps(index_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_idx.replace(idx_path)

    return index_payload


if __name__ == "__main__":
    import argparse as _argparse

    _p = _argparse.ArgumentParser(description="JRC Kategori Hafıza Yöneticisi")
    _p.add_argument("--rebuild-categories", action="store_true", help="Tüm geçmiş emirleri ve notları kategorize et")
    _p.add_argument("--classify", type=str, default="", help="Verilen görev metninin kategorilerini ve son 5 emrini göster")
    _p.add_argument("--note", type=str, default="", help="Sonuç notu kaydet")
    _p.add_argument("--task", type=str, default="", help="Notun ait olduğu görev metni")
    _p.add_argument("--categories", type=str, default="", help="Virgülle ayrılmış kategori listesi")
    _p.add_argument("--no", type=int, default=None, help="Emir numarası")
    _args = _p.parse_args()

    if _args.rebuild_categories:
        res = rebuild_category_memories(ROOT_DIR)
        print(json.dumps({
            "total_categories": res["total_categories"],
            "total_web_jobs": res["total_web_jobs"],
            "total_ctx_notes_scanned": res["total_ctx_notes_scanned"],
            "total_unified_records": res["total_unified_records"],
            "counts": {k: v["count"] for k, v in res["categories"].items()},
        }, ensure_ascii=False, indent=2))
    elif _args.classify:
        cats, blk = build_category_context_block(_args.classify, cwd=ROOT_DIR)
        print(f"Seçilen Kategoriler: {', '.join(cats)}\n\n{blk}")
    elif _args.note:
        cat_list = [c.strip() for c in _args.categories.split(",") if c.strip()] if _args.categories else None
        out = record_order_result(
            ROOT_DIR,
            task=_args.task or _args.note,
            result_text=_args.note,
            categories=cat_list,
            no=_args.no,
        )
        print(json.dumps(out, ensure_ascii=False, indent=2))
