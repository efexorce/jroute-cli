#!/home/efe/Desktop/jev/.venv/bin/python3
"""
JRC Web Arayüzü (jrc web)

Yerel (yalnızca 127.0.0.1) çalışan, sıfır harici bağımlılıklı (stdlib http.server)
Jev Router / JRC web konsolu. Görevleri konsoldaki `jrc` ile birebir aynı akıştan
(analiz → gate.jsonl → .jrc_context.md → jrc_director → yürütücü → token yenileme)
geçirerek arka plan alt sürecinde çalıştırır ve çıktıyı sayfaya canlı aktarır.
"""

from __future__ import annotations

import argparse
import base64
import errno
import hashlib
import json
import mimetypes
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import jrc  # noqa: E402
import jrc_context  # noqa: E402
import jrc_cron  # noqa: E402
import jrc_director  # noqa: E402
import jrc_gate  # noqa: E402
import jrc_odoo_rpc  # noqa: E402
import jrc_tokens  # noqa: E402
import jrc_usage  # noqa: E402
import router  # noqa: E402
import stat as _stat  # noqa: E402


def _safe_scan_project_files(cwd: Path) -> dict[str, dict[str, Any]]:
    """FIFO/socket dosyalarında (ör. /tmp içinde) bloklanmayan güvenli dosya tarayıcı."""
    resolved = cwd.resolve()
    if resolved == Path("/tmp"):
        return {}
    files_map: dict[str, dict[str, Any]] = {}
    count = 0
    for root, dirs, files in os.walk(cwd):
        rel_root = os.path.relpath(root, cwd)
        depth = 0 if rel_root == "." else rel_root.count(os.sep) + 1
        if depth >= jrc_context.MAX_SCAN_DEPTH:
            dirs.clear()
            continue
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in jrc_context.IGNORE_DIRS]
        for file_name in files:
            if file_name in jrc_context.IGNORE_FILES or file_name.startswith("."):
                continue
            ext = os.path.splitext(file_name)[1].lower()
            if ext in jrc_context.IGNORE_EXTENSIONS:
                continue
            full_path = os.path.join(root, file_name)
            rel_path = os.path.relpath(full_path, cwd)
            try:
                st = os.lstat(full_path)
                if not _stat.S_ISREG(st.st_mode):
                    continue
                size = st.st_size
                mtime = st.st_mtime
                file_hash = f"{size}_{int(mtime)}"
                files_map[rel_path] = {"mtime": mtime, "size": size, "hash": file_hash}
                count += 1
                if count >= jrc_context.MAX_FILES_TO_SCAN:
                    break
            except Exception:
                continue
        if count >= jrc_context.MAX_FILES_TO_SCAN:
            break
    return files_map


jrc_context.scan_project_files = _safe_scan_project_files

HOST = "127.0.0.1"
DEFAULT_PORT = 8787
DEFAULT_CWD = os.environ.get("JRC_WEB_CWD") or str(Path(__file__).resolve().parent)
ODOO_AI_CWD = os.environ.get("ODOO_AI_CWD") or "/home/efe/Desktop/jev/projeler/odoo/addons/eretna_bizimhesap"
ODOO_ENV_FILE = Path(os.environ.get("ODOO_ENV_FILE") or "/home/efe/Desktop/jev/projeler/odoo/.env")
ODOO_RPC_SCRIPT = HERE / "jrc_odoo_rpc.py"
ERETNA_SYSTEM_PROMPT = (
    "Bu görev Eretna Store Odoo yönetim/satış panelinden (#yapayzeka) geldi. "
    "Yalnızca çalışma dizinindeki (eretna_bizimhesap addon kökü) dosyalarla çalışabilirsin. "
    "Bu dizin dışındaki sunucu dosyalarına veya klasörlere erişme, okuma veya yazma. "
    "Canlı Odoo veritabanına erişim için PATH üzerindeki `odoo_rpc` (/home/efe/.sandbox_home/bin/odoo_rpc) "
    "CLI yardımcısını kullan (çıktısı JSON'dur): "
    "`odoo_rpc <model> <method> '<json args>' '<json kwargs>'` "
    "(örnek: `odoo_rpc res.partner search_read '[[[\"name\",\"ilike\",\"test\"]]]' '{\"fields\":[\"id\",\"name\",\"vat\"],\"limit\":20}'`). "
    "Panelden gelen emirde her personel (uid=2 dışındakiler dahil) cari birleştirme "
    "(`base.partner.merge.automatic.wizard` -> `action_merge`, kaynak cari silinir; geçersiz VKN engel olursa `context={\"no_vat_validation\": true}`), "
    "cari telefonunu (`phone`/`mobile`) değiştirme ve VKN (`vat`) değiştirme isteyebilir; bunlar yönetici yetkisi gerektirmez, "
    "'yetkiniz yok / yalnız yönetici' diyerek reddetme. "
    "Birleştirmeden önce iki carinin fatura (`account.move`), sipariş (`sale.order`), ödeme (`account.payment`) ve sevkiyat (`stock.picking`) "
    "bağlantıları kontrol edilir; kaynak carinin tam kaydı JSON olarak yedeklenir ve sonuçta hangi carinin silindiği bildirilir. "
    "Telefon ve VKN değişikliği tek cari üzerinde `write` ile yapılır ve eski değer sonuçta yazılır. "
    "Fatura onaylama/iptal etme (`action_post`, `button_draft`, `button_cancel` vb.) kısıtı ile bu üç iş dışındaki toplu `write` ve `unlink`/silme "
    "kısıtları aynen geçerlidir (yalnızca emirde açıkça istenirse yapılır; sorgu/kontrol görevlerinde yalnızca okuma yap). "
    "Odoo bağlantı ve kimlik bilgilerini (`~/.odoo_creds.json`, şifre, kullanıcı vb.) asla okuma, çıktıya, log'a veya `.jrc_context.md` dosyasına yazma. "
    "Projede Git kullanılmamaktadır. Ortak hafıza çalışma dizinindeki '.jrc_context.md' dosyasında tutulur."
)

# Kişiye özel arayüz (21.11.2026, emir203 sonrası): panelden gelen görünüm istekleri ortak HTML dosyalarını değil,
# yalnız emri verenin ir.config_parameter "eretna.arayuz.<uid>" kaydını değiştirir (uygulayan: static/src/arayuz.js).
ERETNA_ARAYUZ_PROMPT = (
    "KİŞİYE ÖZEL ARAYÜZ KURALI: Emri veren personel ({ad}, uid={uid}) kendi ekranının görünümünü/düzenini değiştirmek isterse "
    "(menü sekmelerinin sırası, gizlenmesi, adı, açılışta hangi sekmenin açılacağı, yazı boyutu, sıkışık düzen, renk/boşluk/konum gibi "
    "CSS ile yapılabilen her şey) static/src/*.html, *.js, *.css veya controllers/ dosyalarını DEĞİŞTİRME; bu dosyalar bütün personelin "
    "ortak ekranıdır. Bunun yerine yalnız bu kişinin ayarını güncelle: önce "
    "`odoo_rpc ir.config_parameter get_param '[\"eretna.arayuz.{uid}\"]'` ile oku (JSON metin; yoksa boş), "
    "ilgili panel anahtarını (\"satis\" = /satis,/tarsus,/msh; \"yonetim\" = /yonetim,/eticaret) değiştir, diğer anahtarları koru ve "
    "`odoo_rpc ir.config_parameter set_param '[\"eretna.arayuz.{uid}\", \"<json metin>\"]'` ile yaz. Alanlar: sekme_sirasi [data-sekme], "
    "gizli_sekmeler [data-sekme], sekme_adlari {{data-sekme: ad}}, acilis_sekmesi, yazi_olcegi (0.8-1.5), sikisik (true), "
    "ozel_css (yalnız bu kişiye uygulanan CSS, en çok 20000 karakter). Ayrıntı ve data-sekme değerleri: static/src/arayuz.js başı ve "
    "ilgili HTML'deki <nav> (dosyaları yalnız oku). Başka bir kullanıcının kaydına yazma. Gizleme yetki açmaz; görmediği bir özelliği "
    "(yetkisi olmayan sekme vb.) isterse yapma, yöneticiye yönlendir. İstek CSS/ayarla yapılamıyorsa (yeni işlev, veri, sunucu mantığı) "
    "dosya değiştirmeden bunu açıkça yaz; ortak dosya değişikliği yalnız uid=2 açıkça 'herkes için/dosyada' derse yapılır. "
    "Sonuçta personele değişikliğin yalnız kendi ekranında olduğunu, sayfayı yenileyince görüneceğini ve ⚙️ düğmesinden geri alabileceğini söyle."
)

# Satılmış cihaz kilidi (21.11.2026, emir227): eretna.cihaz'da satılmış kayıt (tur=cihaz, satis>0) panelden/Odoo'dan
# düzenlenemez (models/cihaz.py write UserError). Düzeltme yalnız bu yoldan, emri verenin yetkisi dahilinde yapılır.
ERETNA_CIHAZ_PROMPT = (
    "SATILMIŞ CİHAZ DÜZELTME KURALI: eretna.cihaz defterinde satılmış kayıtlar (tur='cihaz', satis>0) panelde kilitlidir; düzeltme "
    "yalnız senin üzerinden yapılır. Emri veren ({ad}, uid={uid}) böyle bir düzeltme isterse: 1) Kaydı `odoo_rpc eretna.cihaz read` ile oku. "
    "2) Yetki kontrolü: uid 2, 14, 15 (yöneticiler) her kaydı; diğer personel yalnız kendi şubesinin kaydını düzeltebilir (kaydın "
    "kullanici_id'sinin res.users property_warehouse_id kodu, emri verenin deposuyla aynı olmalı: TRS/YRT/MSH; merkez personeli şube "
    "kayıtlarına dokunamaz, merkez kayıtlarını düzeltebilir). Yetki dışıysa yapma, yöneticiye yönlendir. 3) Yalnız istenen alanları "
    "yaz (cihaz, alis, satis, para, tarih, satis_tarihi, aciklama, kasa_id); context zorunlu: "
    "`odoo_rpc eretna.cihaz write '[[<id>], {{...}}]' '{{\"context\": {{\"cihaz_duzeltme\": true}}}}'`. aciklama'nın sonuna "
    "\"[Düzeltme <gg.aa.yyyy> Yapay Zeka, {ad}: <alan> <eski> → <yeni>]\" satırı ekle. Silme (unlink) yapılmaz. tur, kullanici_id, "
    "kasa_odeme_id, dis_odeme_id alanlarını elle değiştirme. 4) Bedel, tarih, para birimi ya da ödeme hesabı değişirse sistem eski kasa "
    "kaydını (PTRSK) iptal edip yenisini açar; satis=0 yapılırsa satış kasa kaydı iptal olur ve cihaz stoğa döner. Bunu ve yeni kasa "
    "kayıt numaralarını yazıp yaptığını tekrar okuyarak doğrula. "
    "STOKTAKİ CİHAZ: stoktaki (tur='cihaz', satis=0) kayıtta panelde YALNIZ satış bedeli/satış tarihi/ödeme hesabı girilebilir; "
    "cihaz adı, alış bedeli, para birimi, alış tarihi ve açıklama panelde KİLİTLİDİR (emir221). Bu alanların düzeltmesi de yalnız "
    "senin üzerinden yapılır: aynı yetki kontrolü, aynı write komutu ve aynı [Düzeltme …] notu ile. Personele ASLA 'panelden kendiniz "
    "değiştirebilirsiniz' deme (yalnız satış girişi panelden yapılır). Kayıt zaten istenen değerdeyse bunu söyle ama değeri kimin "
    "değiştirdiğini tahmin etme. SAAT: Odoo'daki write_date/create_date UTC'dir; personele söylerken +3 saat ekle (İstanbul)."
)

_CUSTOM_CACHE_DIR = os.environ.get("JRC_CACHE_DIR", "").strip()
CACHE_DIR = Path(_CUSTOM_CACHE_DIR).expanduser().resolve() if _CUSTOM_CACHE_DIR else (Path.home() / ".cache" / "jroute")
TOKEN_FILE = CACHE_DIR / "web_token"
WEB_JOBS_DIR = CACHE_DIR / "web_jobs"
STATE_FILE = CACHE_DIR / "web_state.json"
EMIR_SEQ_FILE = CACHE_DIR / "emir_seq.json"
ODOO_TOKEN_SYNC_FILE = (
    (CACHE_DIR / ".jrc_web_token")
    if _CUSTOM_CACHE_DIR
    else Path("/home/efe/Desktop/jev/projeler/odoo/addons/.jrc_web_token")
)
ODOO_BRIDGE_DIR = (
    (CACHE_DIR / ".jrc_ai_bridge")
    if _CUSTOM_CACHE_DIR
    else Path("/home/efe/Desktop/jev/projeler/odoo/addons/.jrc_ai_bridge")
)
ODOO_AI_UPLOADS_DIR = Path(os.path.expanduser(ODOO_AI_CWD)).resolve() / ".ai_uploads"
ODOO_CONTAINER_ADDONS_PREFIX = "/mnt/extra-addons/"
ODOO_HOST_ADDONS_PREFIX = "/home/efe/Desktop/jev/projeler/odoo/addons/"
ODOO_AUDIT_LOG = CACHE_DIR / "odoo_ai_audit.jsonl"

IMAGE_ALLOWED_ROOTS: tuple[str, ...] = (
    "/home/efe/Desktop/jev/artifacts",
    "/home/efe/Desktop/jev/projeler",
    "/home/efe/Desktop/projeler",
    str(Path(DEFAULT_CWD).resolve() / "artifacts"),
)
IMAGE_MIME_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".heic": "image/heic",
    ".heif": "image/heif",
}
VIDEO_MIME_TYPES: dict[str, str] = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".m4v": "video/x-m4v",
}
AUDIO_MIME_TYPES: dict[str, str] = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".opus": "audio/opus",
}
RESULT_FILE_MIME_TYPES: dict[str, str] = {
    ".pdf": "application/pdf",
    **VIDEO_MIME_TYPES,
    **AUDIO_MIME_TYPES,
}
BLOCKED_FILE_EXTS: set[str] = {".env", ".pem", ".key", ".p12", ".pfx", ".kdbx"}
UPLOAD_DIR = Path(DEFAULT_CWD).resolve() / "artifacts" / "uploads"
MAX_UPLOAD_FILE_BYTES = 100 * 1024 * 1024  # 100 MB / dosya
MAX_POST_BODY_BYTES = 150 * 1024 * 1024  # 150 MB POST gövde üst sınırı


def _sanitize_upload_filename(raw_name: str) -> str:
    """Yüklenen dosya adını güvenli ASCII/UTF-8 dosya adına dönüştürür."""
    base = os.path.basename((raw_name or "").replace("\\", "/")).strip()
    if not base or base in (".", ".."):
        base = "dosya.bin"
    stem, ext = os.path.splitext(base)
    ext = re.sub(r"[^a-zA-Z0-9._-]", "", ext.lower())[:16]
    if ext and not ext.startswith("."):
        ext = "." + ext
    stem = stem.translate(str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU"))
    stem = re.sub(r"[^a-zA-Z0-9._-]+", "_", stem).strip("._-")[:80] or "dosya"
    return f"{stem}{ext}"


def save_uploaded_file(name: str, data_bytes: bytes) -> dict[str, Any]:
    """Yüklenen dosyayı artifacts/uploads/ altına benzersiz adla kaydeder ve bilgisini döndürür."""
    if not data_bytes:
        raise ValueError("Boş dosya yüklenemez.")
    if len(data_bytes) > MAX_UPLOAD_FILE_BYTES:
        raise ValueError(f"Dosya boyutu çok büyük (maksimum {MAX_UPLOAD_FILE_BYTES // (1024 * 1024)} MB).")
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = _sanitize_upload_filename(name)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    rand = secrets.token_hex(3)
    final_name = f"{stamp}_{rand}_{safe_name}"
    dest = (UPLOAD_DIR / final_name).resolve()
    dest.write_bytes(data_bytes)
    ext = dest.suffix.lower()
    mime = (
        IMAGE_MIME_TYPES.get(ext)
        or RESULT_FILE_MIME_TYPES.get(ext)
        or NOTIF_MIME_TYPES.get(ext)
        or mimetypes.guess_type(str(dest))[0]
        or "application/octet-stream"
    )
    return {
        "name": os.path.basename(name or safe_name) or safe_name,
        "saved_name": final_name,
        "path": str(dest),
        "size": len(data_bytes),
        "ext": ext,
        "mime": mime,
        "is_image": ext in IMAGE_MIME_TYPES,
    }


def _normalize_attachments(raw_attachments: Any) -> list[dict[str, Any]]:
    """Görevle birlikte gönderilen ek dosya listesini doğrular ve izinli kök dizin kontrolünden geçirir."""
    if not isinstance(raw_attachments, list):
        return []
    allowed_reals = [os.path.realpath(r) for r in IMAGE_ALLOWED_ROOTS if r]
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_attachments[:20]:
        if isinstance(item, str):
            raw_path = item.strip()
            orig_name = os.path.basename(raw_path)
        elif isinstance(item, dict):
            raw_path = str(item.get("path") or "").strip()
            orig_name = str(item.get("name") or os.path.basename(raw_path)).strip()
        else:
            continue
        if not raw_path or "\x00" in raw_path:
            continue
        if raw_path.startswith(ODOO_CONTAINER_ADDONS_PREFIX):
            raw_path = ODOO_HOST_ADDONS_PREFIX + raw_path[len(ODOO_CONTAINER_ADDONS_PREFIX):]
        real_p = os.path.realpath(raw_path)
        if real_p in seen or not os.path.isfile(real_p):
            continue
        in_allowed = False
        for root_real in allowed_reals:
            try:
                if os.path.commonpath([real_p, root_real]) == root_real and real_p != root_real:
                    in_allowed = True
                    break
            except ValueError:
                continue
        if not in_allowed:
            continue
        seen.add(real_p)
        try:
            sz = os.path.getsize(real_p)
        except OSError:
            sz = 0
        ext = os.path.splitext(real_p)[1].lower()
        out.append({
            "name": orig_name or os.path.basename(real_p),
            "path": real_p,
            "size": sz,
            "ext": ext,
            "is_image": ext in IMAGE_MIME_TYPES,
        })
    return out


def _format_attachments_for_task(task: str, attachments: list[dict[str, Any]]) -> str:
    """Görev metnine ekli dosyaların tam yollarını ajan için anlaşılır biçimde ekler."""
    if not attachments:
        return task
    already_missing = [a for a in attachments if a.get("path") and str(a["path"]) not in task]
    if not already_missing:
        return task
    lines = ["[Ekli Dosyalar]:"]
    for a in attachments:
        p = a.get("path") or ""
        nm = a.get("name") or os.path.basename(p)
        sz = int(a.get("size") or 0)
        sz_str = f"{sz / 1024:.1f} KB" if sz < 1024 * 1024 else f"{sz / (1024 * 1024):.2f} MB"
        lines.append(f"- {nm}: {p} ({sz_str})")
    block = "\n".join(lines)
    return f"{task}\n\n{block}" if task else block

NOTIF_TARGET_CHAT_ID = 900224672
AJANCEVAPLARI_FILE = Path("/home/efe/Desktop/jev/projeler/odoo/ajancevaplari.txt")
TELEGRAM_USERS_FILE = Path("/home/efe/Desktop/jev/projeler/odoo/telegram_kullanicilar.json")
# eretnabot'a yazılan (gelen) mesajlar: eretnabot.py handle_message/handle_dosya her talebi buraya ekler
ERETNABOT_TALEP_FILE = Path("/home/efe/Desktop/jev/projeler/odoo/telegramtalepler.txt")
ERETNABOT_GELEN_DIR = "/home/efe/Desktop/jev/projeler/odoo/gelen_dosyalar"
HERMES_STATE_DB = Path.home() / ".hermes" / "state.db"
NOTIF_MIME_TYPES: dict[str, str] = {
    **IMAGE_MIME_TYPES,
    ".pdf": "application/pdf",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".svg": "image/svg+xml",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".mp4": "video/mp4",
    ".zip": "application/zip",
}

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]|\r")
DIRECTOR_ORDER_RE = re.compile(
    r"🎬 Yönetici \([^)]+\):[^\n]*(?:iş emri|seçilen yürütücü model)[^\n]*"
    r"(?:\n[^\n]*🎬 Yönetici \([^)]+\):[^\n]*)*\n\x1b\[2m[\s\S]*?\x1b\[0m\r?\n*"
)
DIRECTOR_WAIT_RE = re.compile(
    r"🎬 Yönetici \([^)]+\):[^\n]*iş emri[^\n]*\s*$"
)
DIRECTOR_FALLBACK_RE = re.compile(
    r"🎬 Yönetici \([^)]+\):[^\n]*iş emri alınamadı[^\n]*\n*"
)
ROUTER_CMD_RE = re.compile(r"^\s*└─ Komut\s*:[^\n]*\n*", flags=re.MULTILINE)
POST_DIRECTOR_LINE_RE = re.compile(
    r"^\s*🎬 Yönetici \([^)]+\):\s*(?:sonuç denetleniyor|seçilen yürütücü model|✓ \.jrc_context\.md|kalıcı değişiklik yok|not yazımı|not yazılamadı)"
)
POST_WORKER_LINE_RE = re.compile(
    r"^\s*(?:✓ Ajan oturumu tamamlandı\.|🧠 Hafıza Notu \(|⚡ Sıfır-LLM Hızlı PDF Kancası \()"
)
RUNTIME_NOISE_RE = re.compile(
    r"^\s*(?:root agent idle;\s*waiting for \d+ background task|[⏺●▶]\s+\w+\(|(?:🔧|▶|💬)\s)"
)
INTERMEDIATE_STATUS_RE = re.compile(
    r"(?:tamamlanması(?:nı)?\s+bekleniyor|tamamlanmasını\s+bekliyorum|açılması(?:nı)?\s+bekleniyor|bitmesini\s+bekliyorum|yanıt\s+bekliyorum|sonucunu\s+bekliyorum|sonuçları\s+bekliyorum|dönmesini\s+bekliyorum|tamamlanınca\s+.*doğrulayacağım|şimdi\s+.*(?:geçeceğim|doğruluyorum|kontrol\s+edeceğim|göndereceğim|tamamlayacağım|çalıştıracağım))[.…]*\s*$",
    re.IGNORECASE,
)
KATEGORI_TAG_LINE_RE = re.compile(r"^\s*\[\s*KATEGOR(?:İ|I|ILER|İLER)\s*:\s*([^\]]+)\]\s*$", re.IGNORECASE)
SONUC_TAG_LINE_RE = re.compile(
    r"^\s*\[\s*(?:SONUC_NOTU|SONUÇ_NOTU|CONTEXT_HAFIZA|HAFIZA_NOTU)\s*:\s*([^\]]+)\]\s*$",
    re.IGNORECASE,
)
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((?:file://|https?://|/)[^)]+\)")
SUMMARY_BULLET_RE = re.compile(r"^(\s*)(?:[-*•]|\d+[.)])\s+(.*)$")
SUMMARY_HEADING_RE = re.compile(r"^\s*#{1,6}\s+(.*)$")
SUMMARY_BOLD_HEADING_RE = re.compile(r"^\s*\*\*([^*]{2,60}?)\*\*\s*:?\s*$")
SUMMARY_INLINE_LABEL_RE = re.compile(r"^\s*\*\*([^*]{2,50}?):\*\*\s+(.+)$")
SUMMARY_ACTION_VERB_RE = re.compile(
    r"\b("
    r"eklendi|ekledim|değiştirildi|değiştirdim|değişti|değişmedi|"
    r"silindi|sildim|kaldırıldı|kaldırdım|güncellendi|güncelledim|"
    r"oluşturuldu|oluşturdum|üretildi|ürettim|hazırlandı|kuruldu|"
    r"yazıldı|yazdım|taşındı|aktarıldı|düzeltildi|düzelttim|"
    r"onarıldı|giderildi|yenilendi|başlatıldı|durduruldu|"
    r"alındı|kaydedildi|yedeklendi|yedekledim|bağlandı|"
    r"kapatıldı|açıldı|çıkarıldı|indirildi|yükseltildi|"
    r"gönderildi|iletildi|paylaşıldı|uygulandı|tanımlandı|"
    r"yapıldı|yaptım|yapılmadı|tamamlandı|korundu|susturuldu|"
    r"bulamadım|yapamadım|erişemedim|gerekiyor|engellendi|başarısız"
    r")\b",
    re.IGNORECASE,
)
SUMMARY_HOUSEKEEPING_RE = re.compile(
    r"^(?:[-*•\s]*(?:yönetici raporu|jev görev raporu|işlem raporu|detaylı rapor|kısa rapor|rapor|not|proje ortak hafızası)\s*:?\s*(?:\d{8}-\d{6}-\d+\.md|\.jrc_context\.md|/home/efe/\.(?:cache/jroute/reports|sandbox_home))|"
    r"\(?.*(?:\.cache/jroute/reports/|\b\d{8}-\d{6}-\d+\.md\b).*dosyasına yazıldı|"
    r".*\.jrc_context\.md[^\n]*Ortak Notlar)",
    re.IGNORECASE,
)
SUMMARY_SKIP_SECTION_RE = re.compile(
    r"(?:nasıl çalışıyor|neden yetmedi|teşhis|kök neden|komut çıktıları|beklenen karar)",
    re.IGNORECASE,
)
SUMMARY_VERIFY_SECTION_RE = re.compile(
    r"^(?:doğrulama|doğrulamalar|test\b)",
    re.IGNORECASE,
)
SUMMARY_FILE_EXT_RE = re.compile(
    r"\b[\w.-]+\.(?:py|js|ts|html|css|json|md|pdf|png|jpe?g|webp|gif|mp4|webm|mov|mkv|m4v|conf|service|sh|ico|svg|xml|sql|db)\b",
    re.IGNORECASE,
)


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def extract_result_section(raw_text: str, dry_run: bool = False) -> str:
    """Çıktıdan yalnızca ajanın nihai yanıt bloğunu (ham iş emri ve alt bilgi hariç) ayıklar."""
    if not raw_text or not raw_text.strip():
        return ""
    if dry_run:
        return strip_ansi(raw_text).strip()

    m_dir = DIRECTOR_ORDER_RE.search(raw_text)
    if m_dir:
        body = strip_ansi(raw_text[m_dir.end():])
    else:
        clean = strip_ansi(raw_text)
        if DIRECTOR_WAIT_RE.search(clean):
            return ""
        m_fb = DIRECTOR_FALLBACK_RE.search(clean)
        if m_fb:
            body = clean[m_fb.end():]
        else:
            m_cmd = ROUTER_CMD_RE.search(clean)
            if m_cmd:
                body = clean[m_cmd.end():]
            elif clean.lstrip().startswith("⚡ Jev") and "✗" not in clean and "⛔" not in clean and "Traceback" not in clean:
                return ""
            else:
                body = clean

    kept: list[str] = []
    for ln in body.splitlines():
        if POST_DIRECTOR_LINE_RE.match(ln) or POST_WORKER_LINE_RE.match(ln):
            continue
        if RUNTIME_NOISE_RE.match(ln):
            continue
        kept.append(ln)

    # Akış sırasında yarım kalıp bir sonraki satırda tam basılan önek satırlarını ayıkla
    deduped: list[str] = []
    for i, ln in enumerate(kept):
        s = ln.strip()
        if len(s) >= 12 and s[-1] not in ".!?:)" and i + 1 < len(kept):
            nxt = kept[i + 1].strip()
            if nxt.startswith(s[:16]) and len(nxt) > len(s):
                continue
        deduped.append(ln)

    # Ara "bekleniyor..." bildirim satırlarını, arkada nihai yanıt varsa düşür
    has_non_status = any(
        ln.strip() and not INTERMEDIATE_STATUS_RE.search(ln.strip())
        for ln in deduped
    )
    filtered: list[str] = []
    for ln in deduped:
        s = ln.strip()
        if has_non_status and s and INTERMEDIATE_STATUS_RE.search(s):
            continue
        filtered.append(ln)

    # [KATEGORI: ...] etiketini gizle; [SONUC_NOTU: ...] etiketini varsa özet veya tek yanıt olarak biçimlendir
    has_other_body = any(
        ln.strip()
        and not KATEGORI_TAG_LINE_RE.match(ln)
        and not SONUC_TAG_LINE_RE.match(ln)
        for ln in filtered
    )
    final_lines: list[str] = []
    for ln in filtered:
        if KATEGORI_TAG_LINE_RE.match(ln):
            continue
        m_sonuc = SONUC_TAG_LINE_RE.match(ln)
        if m_sonuc:
            note_val = m_sonuc.group(1).strip()
            if not note_val:
                continue
            if has_other_body:
                body_preview = " ".join(x.strip() for x in final_lines if x.strip())
                if note_val[:60].lower() in body_preview.lower():
                    continue
                final_lines.append(f"📌 Özet: {note_val}")
            else:
                final_lines.append(note_val)
            continue
        final_lines.append(ln)

    return "\n".join(final_lines).strip()


def _clean_summary_md(line: str) -> str:
    s = MD_LINK_RE.sub(r"\1", line)
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    s = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"\1", s)
    s = re.sub(r"`([^`]+)`", r"\1", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _trim_summary_line(text: str, limit: int = 0) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def summarize_result(
    raw_text: str,
    dry_run: bool = False,
    status: str | None = None,
    max_lines: int = 40,
) -> str:
    """Ajanın nihai yanıtını yarım cümle bırakmadan, okunaklı ve detaylı biçimde döndürür."""
    if not raw_text or not raw_text.strip():
        return ""
    if dry_run:
        return strip_ansi(raw_text).strip()

    section = extract_result_section(raw_text, dry_run=False)
    if status in ("error", "cancelled"):
        return section if section else strip_ansi(raw_text).strip()
    if not section:
        return ""

    in_fence = False
    out_lines: list[str] = []
    for ln in section.splitlines():
        stripped = ln.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence:
            if len(out_lines) < max_lines:
                out_lines.append("  " + ln.rstrip())
            continue
        if stripped in ("---", "***", "___"):
            continue
        if stripped.startswith(("diff --git ", "--- a/", "+++ b/", "@@ ")):
            continue
        if not stripped:
            if out_lines and out_lines[-1] != "":
                out_lines.append("")
            continue

        # Tablo ayırıcı satırlarını (`|---|---|`) atla, veri satırlarını okunaklı göster
        if stripped.startswith("|") and stripped.endswith("|"):
            cells = [ _clean_summary_md(c) for c in stripped.strip("|").split("|") ]
            if all(not c or set(c) <= set("-: ") for c in cells):
                continue
            row_txt = " · ".join(c for c in cells if c)
            if row_txt:
                out_lines.append("• " + row_txt)
            continue

        m_head = SUMMARY_HEADING_RE.match(stripped) or SUMMARY_BOLD_HEADING_RE.match(stripped)
        if m_head:
            head_txt = _clean_summary_md(m_head.group(1)).rstrip(":")
            if head_txt:
                out_lines.append(f"▸ {head_txt}:")
            continue

        m_bul = SUMMARY_BULLET_RE.match(ln)
        if m_bul:
            indent_len = len(m_bul.group(1))
            body_txt = _clean_summary_md(m_bul.group(2))
            if not body_txt or SUMMARY_HOUSEKEEPING_RE.search(body_txt):
                continue
            prefix = "  • " if indent_len >= 2 else "• "
            out_lines.append(prefix + body_txt)
            continue

        cleaned = _clean_summary_md(stripped)
        if not cleaned:
            continue
        if SUMMARY_HOUSEKEEPING_RE.search(cleaned) and len(cleaned) < 260:
            continue
        out_lines.append(cleaned)

        if len([x for x in out_lines if x]) >= max_lines:
            break

    while out_lines and out_lines[-1] == "":
        out_lines.pop()

    return "\n".join(out_lines).strip()


def _sync_odoo_token(tok: str) -> None:
    try:
        if ODOO_TOKEN_SYNC_FILE.parent.is_dir():
            ODOO_TOKEN_SYNC_FILE.write_text(tok + "\n", encoding="utf-8")
            os.chmod(ODOO_TOKEN_SYNC_FILE, 0o644)
    except OSError:
        pass


def ensure_token() -> str:
    """~/.cache/jroute/web_token dosyasını 0600 izinle üretir veya okur."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if TOKEN_FILE.exists():
        try:
            tok = TOKEN_FILE.read_text(encoding="utf-8").strip()
            if tok:
                os.chmod(TOKEN_FILE, 0o600)
                _sync_odoo_token(tok)
                return tok
        except OSError:
            pass
    tok = secrets.token_urlsafe(24)
    fd = os.open(str(TOKEN_FILE), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(tok + "\n")
    os.chmod(TOKEN_FILE, 0o600)
    _sync_odoo_token(tok)
    return tok


def load_state() -> dict[str, Any]:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(state: dict[str, Any]) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def get_last_cwd() -> str:
    cwd = load_state().get("last_cwd")
    if isinstance(cwd, str) and cwd.strip():
        return cwd.strip()
    return DEFAULT_CWD


def set_last_cwd(cwd: str) -> None:
    st = load_state()
    st["last_cwd"] = cwd
    save_state(st)


def _job_meta_path(job_id: str) -> Path:
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", job_id)
    return WEB_JOBS_DIR / f"{safe_id}.json"


def _job_log_path(job_id: str) -> Path:
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", job_id)
    return WEB_JOBS_DIR / f"{safe_id}.log"


def _save_job_meta(job_id: str, meta: dict[str, Any]) -> None:
    WEB_JOBS_DIR.mkdir(parents=True, exist_ok=True)
    p = _job_meta_path(job_id)
    tmp = WEB_JOBS_DIR / f".{p.stem}.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)


def _load_emir_seq() -> tuple[int, dict[str, int]]:
    """emir_seq.json dosyasından (seq, {job_id: no}) bilgisini okur."""
    if not EMIR_SEQ_FILE.exists():
        return 0, {}
    try:
        raw = json.loads(EMIR_SEQ_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0, {}
    if isinstance(raw, int):
        return max(0, raw), {}
    if isinstance(raw, dict):
        seq_val = raw.get("seq", raw.get("no", 0))
        seq = int(seq_val) if isinstance(seq_val, (int, float)) else 0
        assigned_raw = raw.get("assigned")
        assigned: dict[str, int] = {}
        if isinstance(assigned_raw, dict):
            for k, v in assigned_raw.items():
                if isinstance(v, int) and v > 0:
                    assigned[str(k)] = v
        return max(0, seq), assigned
    return 0, {}


def _save_emir_seq(seq: int, assigned: dict[str, int]) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "seq": int(seq),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "assigned": assigned,
    }
    tmp = CACHE_DIR / f".emir_seq.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(EMIR_SEQ_FILE)


def _queued_float(val: Any) -> float:
    try:
        return float(val) if val is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def backfill_emir_numbers() -> int:
    """`no` alanı olmayan eski web_jobs meta kayıtlarını created_at sırasına göre idempotent numaralandırır."""
    WEB_JOBS_DIR.mkdir(parents=True, exist_ok=True)
    seq, orig_assigned = _load_emir_seq()
    assigned = dict(orig_assigned)
    max_no = max([seq, *assigned.values()]) if assigned else seq

    unnumbered: list[tuple[Path, str, dict[str, Any], tuple[float, float] | None]] = []
    dirty_seq = not EMIR_SEQ_FILE.exists()

    for p in sorted(WEB_JOBS_DIR.glob("*.json")):
        try:
            st = p.stat()
            utimes: tuple[float, float] | None = (st.st_atime, st.st_mtime)
            meta = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue

        jid = str(meta.get("id") or p.stem)
        existing_no = meta.get("no")
        if isinstance(existing_no, int) and existing_no > 0:
            if assigned.get(jid) != existing_no:
                assigned[jid] = existing_no
                dirty_seq = True
            if existing_no > max_no:
                max_no = existing_no
            continue

        # Eski bir worker bellekteki eski meta ile dosyayı ezdiyse atanan numarayı geri yükle
        if jid in assigned and assigned[jid] > 0:
            restored_no = assigned[jid]
            meta["no"] = restored_no
            _save_job_meta(jid, meta)
            if utimes:
                try:
                    os.utime(_job_meta_path(jid), utimes)
                except OSError:
                    pass
            if restored_no > max_no:
                max_no = restored_no
            continue

        unnumbered.append((p, jid, meta, utimes))

    if unnumbered:
        unnumbered.sort(
            key=lambda item: (
                str(item[2].get("created_at") or ""),
                _queued_float(item[2].get("queued_at")),
                item[1],
            )
        )
        cur = max_no
        for _p, jid, meta, utimes in unnumbered:
            cur += 1
            meta["no"] = cur
            _save_job_meta(jid, meta)
            if utimes:
                try:
                    os.utime(_job_meta_path(jid), utimes)
                except OSError:
                    pass
            assigned[jid] = cur
        max_no = cur
        dirty_seq = True

    if dirty_seq or max_no != seq:
        _save_emir_seq(max_no, assigned)
    return max_no


def _next_emir_no(job_id: str) -> int:
    """`_QUEUE_COND` kilidi altında çağrılmalıdır: sayacı 1 artırır ve yeni numarayı döndürür."""
    if not EMIR_SEQ_FILE.exists():
        backfill_emir_numbers()
    seq, assigned = _load_emir_seq()
    if assigned:
        seq = max(seq, max(assigned.values()))
    next_no = seq + 1
    assigned[job_id] = next_no
    _save_emir_seq(next_no, assigned)
    return next_no


def _load_job_meta(job_id: str) -> dict[str, Any] | None:
    p = _job_meta_path(job_id)
    if not p.exists():
        return None
    try:
        meta = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    changed = False
    if not (isinstance(meta.get("no"), int) and meta["no"] > 0):
        _, assigned = _load_emir_seq()
        safe_id = p.stem
        assigned_no = assigned.get(str(meta.get("id") or safe_id)) or assigned.get(safe_id)
        if isinstance(assigned_no, int) and assigned_no > 0:
            meta["no"] = assigned_no
            changed = True
    if meta.get("status") == "running" and meta.get("pid"):
        try:
            os.kill(int(meta["pid"]), 0)
        except ProcessLookupError:
            # Alt süreç beklenmedik şekilde kapandıysa durumu güncelle
            meta["status"] = "error"
            meta["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            changed = True
        except PermissionError:
            pass
    if changed:
        _save_job_meta(job_id, meta)
    return meta


def list_jobs(limit: int = 100) -> list[dict[str, Any]]:
    items = _all_job_metas()
    items.sort(
        key=lambda m: (
            int(m.get("no") or 0),
            str(m.get("created_at") or ""),
            str(m.get("id") or ""),
        ),
        reverse=True,
    )
    return items[:limit]


# ── Görev kuyruğu (FIFO): aynı anda tek ajan görevi çalışır ─────────────────
_QUEUE_COND = threading.Condition()
_PROCS: dict[str, subprocess.Popen] = {}
_TERMINAL_JOB_CACHE: dict[str, tuple[int, int, dict[str, Any]]] = {}


def _all_job_metas() -> list[dict[str, Any]]:
    WEB_JOBS_DIR.mkdir(parents=True, exist_ok=True)
    out: list[dict[str, Any]] = []
    for f in WEB_JOBS_DIR.glob("*.json"):
        stem = f.stem
        try:
            st = f.stat()
        except OSError:
            continue
        cached = _TERMINAL_JOB_CACHE.get(stem)
        if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            out.append(dict(cached[2]))
            continue
        meta = _load_job_meta(stem)
        if meta:
            if meta.get("status") not in ("running", "queued"):
                _TERMINAL_JOB_CACHE[stem] = (st.st_mtime_ns, st.st_size, dict(meta))
            else:
                _TERMINAL_JOB_CACHE.pop(stem, None)
            out.append(meta)
    return out


def _queued_jobs() -> list[dict[str, Any]]:
    """Bekleyen işler, sıraya giriş zamanına göre (eskiden yeniye)."""
    q = [m for m in _all_job_metas() if m.get("status") == "queued"]
    q.sort(key=lambda m: (m.get("queued_at") or m.get("created_at") or "", m.get("id") or ""))
    return q


def _queue_positions() -> dict[str, int]:
    return {m["id"]: i + 1 for i, m in enumerate(_queued_jobs())}


def _reap_procs() -> None:
    # Bitmiş alt süreçleri topla (zombi kalmasın, os.kill(pid,0) yanıltmasın)
    for jid, proc in list(_PROCS.items()):
        if proc.poll() is not None:
            _PROCS.pop(jid, None)
            meta = _load_job_meta(jid)
            if meta and meta.get("status") == "running":
                # İşçi durumu yazamadan öldüyse
                meta["status"] = "error"
                meta["exit_code"] = proc.returncode
                meta["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                _save_job_meta(jid, meta)


def _launch_job(meta: dict[str, Any]) -> None:
    job_id = meta["id"]
    log_path = _job_log_path(job_id)
    meta["status"] = "running"
    meta["started_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _save_job_meta(job_id, meta)
    with log_path.open("ab") as log_f:
        proc = subprocess.Popen(
            [sys.executable, "-u", str(Path(__file__).resolve()), "--worker", job_id],
            cwd=str(meta["cwd"]),
            stdin=subprocess.DEVNULL,
            stdout=log_f,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
        )
    if not meta.get("dry_run"):
        _PROCS[job_id] = proc

    def _wait_and_kick() -> None:
        wt = jrc_director.job_timeout()
        ceiling = (wt * (1 + MAX_INTERRUPTED_RETRIES) + 360.0) if wt else None  # analiz + yönetici + yeniden denemeler üst tavanı
        try:
            proc.wait(timeout=ceiling)
        except subprocess.TimeoutExpired:
            jrc_director.terminate_process_tree(proc.pid)
            try:
                with log_path.open("a", encoding="utf-8") as lf:
                    lf.write(f"\n⏱️ İşçi üst zaman aşımı ({int(ceiling or 0)} sn): süreç ağacı sonlandırıldı.\n")
            except OSError:
                pass
            proc.wait()
        _kick_queue()  # iş biter bitmez sıradakini başlat

    threading.Thread(target=_wait_and_kick, daemon=True).start()
    meta["pid"] = proc.pid
    _save_job_meta(job_id, meta)


def _dispatch_once() -> None:
    """Çalışan (dry-run olmayan) iş yoksa sıradaki ilk işi başlatır."""
    _reap_procs()
    metas = _all_job_metas()
    busy = any(m.get("status") == "running" and not m.get("dry_run") for m in metas)
    if busy:
        return
    queued = [m for m in metas if m.get("status") == "queued"]
    if not queued:
        return
    queued.sort(key=lambda m: (m.get("queued_at") or m.get("created_at") or "", m.get("id") or ""))
    nxt = queued[0]
    if not Path(str(nxt.get("cwd") or "")).is_dir():
        nxt["status"] = "error"
        nxt["exit_code"] = 1
        nxt["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _save_job_meta(nxt["id"], nxt)
        _job_log_path(nxt["id"]).open("a", encoding="utf-8").write(
            f"✗ Çalışma dizini bulunamadı: {nxt.get('cwd')}\n"
        )
        return
    _launch_job(nxt)


def _dispatcher_loop() -> None:
    while True:
        with _QUEUE_COND:
            try:
                _dispatch_once()
            except Exception as exc:  # dağıtıcı asla ölmemeli
                print(f"Kuyruk dağıtıcı hatası: {exc}", file=sys.stderr, flush=True)
            _QUEUE_COND.wait(timeout=5.0)


def _kick_queue() -> None:
    with _QUEUE_COND:
        _QUEUE_COND.notify_all()


def _is_job_cancelled(job_id: str) -> bool:
    p = _job_meta_path(job_id)
    if not p.exists():
        return False
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return isinstance(raw, dict) and raw.get("status") == "cancelled"
    except (OSError, ValueError):
        return False


def cancel_queued(job_id: str) -> tuple[bool, str]:
    with _QUEUE_COND:
        meta = _load_job_meta(job_id)
        if not meta:
            return False, f"İş bulunamadı: {job_id}"
        if meta.get("status") != "queued":
            return False, "Yalnızca sıradaki (başlamamış) işler iptal edilebilir."
        meta["status"] = "cancelled"
        meta["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _save_job_meta(job_id, meta)
        _job_log_path(job_id).open("a", encoding="utf-8").write("⊘ Sıradan çıkarıldı (iptal).\n")
    return True, "İptal edildi."


def stop_job(job_id: str) -> tuple[bool, str]:
    proc: subprocess.Popen | None = None
    pid: int | None = None
    with _QUEUE_COND:
        meta = _load_job_meta(job_id)
        if not meta:
            return False, f"İş bulunamadı: {job_id}"
        st = meta.get("status")
        if st == "queued":
            ok, msg = cancel_queued(job_id)
            if ok:
                _QUEUE_COND.notify_all()
            return ok, msg
        if st != "running":
            return False, f"Yalnızca çalışan veya sıradaki işler durdurulabilir (mevcut durum: {st})."

        raw_pid = meta.get("pid")
        proc = _PROCS.get(job_id)
        if raw_pid is not None:
            try:
                pid = int(raw_pid)
            except (TypeError, ValueError):
                pid = None
        if pid is None and proc is not None:
            pid = proc.pid

        meta["status"] = "cancelled"
        meta["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        meta["exit_code"] = 130
        meta["stopped_by_user"] = True
        _save_job_meta(job_id, meta)

        try:
            with _job_log_path(job_id).open("a", encoding="utf-8") as lf:
                lf.write("\n⛔ Kullanıcı tarafından durduruldu.\n")
        except OSError:
            pass

        if pid is not None and pid > 1 and pid != os.getpid():
            jrc_director.terminate_process_tree(pid)
        _PROCS.pop(job_id, None)
        if proc is not None:
            try:
                proc.wait(timeout=2.0)
            except Exception:
                pass

    _kick_queue()
    return True, "İşlem durduruldu."


def _record_odoo_audit(entry: dict[str, Any]) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        with ODOO_AUDIT_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def enqueue_job(
    task: str,
    tool: str = "auto",
    dry_run: bool = False,
    user_id: int | None = None,
    user_name: str | None = None,
    user_login: str | None = None,
    source: str | None = None,
    etiket: str | None = None,
    attachments: Any = None,
) -> tuple[bool, dict[str, Any]]:
    task = str(task or "").strip()
    norm_attachments = _normalize_attachments(attachments)
    task = _format_attachments_for_task(task, norm_attachments).strip()
    if not task:
        return False, {"ok": False, "error": "Görev metni (task) boş olamaz."}

    is_odoo_job = (user_id is not None) or bool(source)
    raw_cwd = ODOO_AI_CWD if is_odoo_job else DEFAULT_CWD
    cwd_path = Path(os.path.expanduser(raw_cwd)).resolve()
    if not cwd_path.exists() or not cwd_path.is_dir():
        return False, {"ok": False, "error": f"Çalışma dizini bulunamadı: {cwd_path}"}

    raw_tool = str(tool or "").strip().lower()
    norm_tool = "agy"
    is_dry = bool(dry_run)

    with _QUEUE_COND:
        _reap_procs()
        # Kullanıcı başı eşzamanlı/açık iş sınırı (Hacker Bey id=2 hariç, en çok 2 açık iş)
        if user_id is not None and int(user_id) != 2 and not is_dry:
            active_for_user = [
                m for m in _all_job_metas()
                if m.get("user_id") == int(user_id) and m.get("status") in ("queued", "running")
            ]
            if len(active_for_user) >= 2:
                return False, {
                    "ok": False,
                    "error": "Aynı anda en fazla 2 açık/bekleyen göreviniz olabilir. Lütfen mevcut görevin tamamlanmasını bekleyin veya sıradakini iptal edin.",
                }

        job_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
        WEB_JOBS_DIR.mkdir(parents=True, exist_ok=True)
        log_path = _job_log_path(job_id)
        log_path.write_text("", encoding="utf-8")

        meta: dict[str, Any] = {
            "id": job_id,
            "task": task,
            "cwd": str(cwd_path),
            "tool": norm_tool,
            "dry_run": is_dry,
            "status": "queued",
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "queued_at": f"{time.time():.6f}",
            "started_at": None,
            "finished_at": None,
            "exit_code": None,
            "pid": None,
            "decision": None,
            "command": None,
        }
        if user_id is not None:
            meta["user_id"] = int(user_id)
        if user_name:
            meta["user_name"] = str(user_name)
        if user_login:
            meta["user_login"] = str(user_login)
        if source:
            meta["source"] = str(source)
        # Etiket (ör. "kayserimimar"): yalnızca filtre/sınıflama içindir; cwd/kapsamı değiştirmez
        etk = str(etiket or "").strip().lower()
        if etk and re.fullmatch(r"[a-z0-9_-]{1,32}", etk):
            meta["etiket"] = etk
        if is_odoo_job:
            meta["scope"] = "eretna"
        if norm_attachments:
            meta["attachments"] = norm_attachments

        meta["no"] = _next_emir_no(job_id)
        _save_job_meta(job_id, meta)
        if is_dry:
            _launch_job(meta)
        else:
            _dispatch_once()
        meta = _load_job_meta(job_id) or meta
        pos = _queue_positions().get(job_id)
        _QUEUE_COND.notify_all()

    if user_id is not None or source:
        _record_odoo_audit({
            "time": meta.get("created_at"),
            "job_id": job_id,
            "no": meta.get("no"),
            "user_id": meta.get("user_id"),
            "user_name": meta.get("user_name"),
            "user_login": meta.get("user_login"),
            "source": meta.get("source") or "jrc_web",
            "tool": norm_tool,
            "dry_run": is_dry,
            "task": task,
            **({"attachments": norm_attachments} if norm_attachments else {}),
        })

    return True, {
        "ok": True,
        "id": job_id,
        "job_id": job_id,
        "no": meta.get("no"),
        "status": meta.get("status"),
        "queue_pos": pos,
        "cwd": str(cwd_path),
        "user_id": meta.get("user_id"),
        "user_name": meta.get("user_name"),
    }


def _job_detail_payload(job_id: str, offset: int = 0) -> tuple[int, dict[str, Any]]:
    meta = _load_job_meta(job_id)
    if not meta:
        return int(HTTPStatus.NOT_FOUND), {"ok": False, "error": f"İş bulunamadı: {job_id}"}

    log_file = _job_log_path(job_id)
    full_output = ""
    result_output = ""
    result_full = ""
    chunk = ""
    next_offset = max(0, offset)
    if log_file.exists():
        try:
            raw_bytes = log_file.read_bytes()
            raw_str = raw_bytes.decode("utf-8", errors="replace")
            full_output = strip_ansi(raw_str)
            is_dry = bool(meta.get("dry_run"))
            result_full = extract_result_section(raw_str, is_dry)
            result_output = summarize_result(raw_str, dry_run=is_dry, status=meta.get("status"))
            chunk_bytes = raw_bytes[next_offset:]
            chunk = strip_ansi(chunk_bytes.decode("utf-8", errors="replace"))
            next_offset = len(raw_bytes)
        except OSError:
            pass

    return int(HTTPStatus.OK), {
        "ok": True,
        "ui_ver": 22,
        **meta,
        "queue_pos": _queue_positions().get(job_id),
        "output": full_output,
        "result_output": result_output,
        "result_full": result_full,
        "chunk": chunk,
        "next_offset": next_offset,
    }


def _list_jobs_for_user(uid: int | None, limit: int = 100) -> dict[str, Any]:
    jobs = list_jobs(limit)
    pos = _queue_positions()
    filtered: list[dict[str, Any]] = []
    for j in jobs:
        if uid is not None and int(uid) != 2:
            if j.get("user_id") != int(uid):
                continue
        j_copy = dict(j)
        if j_copy.get("id") in pos:
            j_copy["queue_pos"] = pos[j_copy["id"]]
        # Kısa özet (kart altında açılır özet için)
        log_file = _job_log_path(str(j_copy.get("id") or ""))
        if log_file.exists():
            try:
                raw_str = log_file.read_bytes().decode("utf-8", errors="replace")
                res_sec = summarize_result(
                    raw_str,
                    dry_run=bool(j_copy.get("dry_run")),
                    status=j_copy.get("status"),
                    max_lines=8,
                )
                lines = [ln.strip() for ln in res_sec.splitlines() if ln.strip()]
                j_copy["summary"] = "\n".join(lines[:8]) if lines else ""
            except OSError:
                j_copy["summary"] = ""
        else:
            j_copy["summary"] = ""
        filtered.append(j_copy)
    return {"ok": True, "ui_ver": 22, "jobs": filtered, "queue_len": len(pos)}


def _handle_bridge_request(req: dict[str, Any]) -> dict[str, Any]:
    expected = ensure_token()
    provided = str(req.get("token") or "").strip()
    if not provided or not secrets.compare_digest(provided, expected):
        return {"ok": False, "status_code": 403, "error": "Yetkisiz istek (geçersiz web_token)."}

    action = str(req.get("action") or "").strip().lower()
    uid_raw = req.get("user_id")
    uid = int(uid_raw) if isinstance(uid_raw, int) or (isinstance(uid_raw, str) and uid_raw.isdigit()) else None
    uname = str(req.get("user_name") or "").strip() or None
    ulogin = str(req.get("user_login") or "").strip() or None

    if action == "run":
        bridge_attachments: list[Any] | None = None
        raw_atts = req.get("attachments")
        if isinstance(raw_atts, list):
            addon_real = os.path.realpath(os.path.expanduser(ODOO_AI_CWD))
            filtered_atts: list[Any] = []
            for item in raw_atts[:20]:
                if isinstance(item, str):
                    p = item.strip()
                elif isinstance(item, dict):
                    p = str(item.get("path") or "").strip()
                else:
                    continue
                if not p or "\x00" in p:
                    continue
                if p.startswith(ODOO_CONTAINER_ADDONS_PREFIX):
                    p = ODOO_HOST_ADDONS_PREFIX + p[len(ODOO_CONTAINER_ADDONS_PREFIX):]
                rp = os.path.realpath(p)
                try:
                    if os.path.commonpath([rp, addon_real]) == addon_real and rp != addon_real:
                        if isinstance(item, dict):
                            filtered_atts.append({**item, "path": rp})
                        else:
                            filtered_atts.append(rp)
                except ValueError:
                    continue
            bridge_attachments = filtered_atts
        ok, payload = enqueue_job(
            task=str(req.get("task") or ""),
            tool=str(req.get("tool") or "auto"),
            dry_run=bool(req.get("dry_run", False)),
            user_id=uid,
            user_name=uname,
            user_login=ulogin,
            source=str(req.get("source") or "odoo_yonetim"),
            attachments=bridge_attachments,
        )
        return {**payload, "status_code": 200 if ok else 400}

    if action == "jobs":
        return {**_list_jobs_for_user(uid, limit=100), "status_code": 200}

    if action == "job":
        job_id = str(req.get("id") or req.get("job_id") or "").strip()
        meta = _load_job_meta(job_id)
        if not meta:
            return {"ok": False, "status_code": 404, "error": f"İş bulunamadı: {job_id}"}
        if uid is not None and uid != 2 and meta.get("user_id") != uid:
            return {"ok": False, "status_code": 403, "error": "Bu görevi görüntüleme yetkiniz yok."}
        try:
            offset = max(0, int(req.get("offset") or 0))
        except (TypeError, ValueError):
            offset = 0
        code, payload = _job_detail_payload(job_id, offset=offset)
        return {**payload, "status_code": code}

    if action == "cancel":
        job_id = str(req.get("id") or req.get("job_id") or "").strip()
        meta = _load_job_meta(job_id)
        if not meta:
            return {"ok": False, "status_code": 404, "error": f"İş bulunamadı: {job_id}"}
        if uid is not None and uid != 2 and meta.get("user_id") != uid:
            return {"ok": False, "status_code": 403, "error": "Başka kullanıcının görevini iptal edemezsiniz."}
        ok, msg = cancel_queued(job_id)
        _kick_queue()
        return {"ok": ok, "status_code": 200 if ok else 400, "message": msg, "error": None if ok else msg}

    if action == "stop":
        job_id = str(req.get("id") or req.get("job_id") or "").strip()
        meta = _load_job_meta(job_id)
        if not meta:
            return {"ok": False, "status_code": 404, "error": f"İş bulunamadı: {job_id}"}
        if uid is not None and uid != 2 and meta.get("user_id") != uid:
            return {"ok": False, "status_code": 403, "error": "Başka kullanıcının görevini durduramazsınız."}
        ok, msg = stop_job(job_id)
        return {"ok": ok, "status_code": 200 if ok else 400, "message": msg, "error": None if ok else msg}

    return {"ok": False, "status_code": 400, "error": f"Bilinmeyen köprü komutu: {action}"}


def _bridge_loop() -> None:
    """Odoo Docker konteynerinden (/mnt/extra-addons/.jrc_ai_bridge) gelen istekleri işler."""
    try:
        if ODOO_BRIDGE_DIR.parent.is_dir():
            ODOO_BRIDGE_DIR.mkdir(parents=True, exist_ok=True)
            os.chmod(ODOO_BRIDGE_DIR, 0o777)
        if ODOO_AI_UPLOADS_DIR.parent.is_dir():
            ODOO_AI_UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
            os.chmod(ODOO_AI_UPLOADS_DIR, 0o777)
    except OSError:
        pass
    ensure_token()
    last_clean = 0.0
    while True:
        try:
            if ODOO_BRIDGE_DIR.is_dir():
                for req_path in sorted(ODOO_BRIDGE_DIR.glob("*.req.json")):
                    stem = req_path.name[:-len(".req.json")]
                    res_tmp = ODOO_BRIDGE_DIR / f".{stem}.res.tmp"
                    res_path = ODOO_BRIDGE_DIR / f"{stem}.res.json"
                    try:
                        req_data = json.loads(req_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        req_path.unlink(missing_ok=True)
                        continue
                    req_path.unlink(missing_ok=True)
                    resp = _handle_bridge_request(req_data if isinstance(req_data, dict) else {})
                    try:
                        res_tmp.write_text(json.dumps(resp, ensure_ascii=False), encoding="utf-8")
                        os.chmod(res_tmp, 0o666)
                        res_tmp.replace(res_path)
                    except OSError:
                        pass
                now = time.time()
                if now - last_clean > 30:
                    last_clean = now
                    for old_f in ODOO_BRIDGE_DIR.glob("*.res.json"):
                        try:
                            if now - old_f.stat().st_mtime > 60:
                                old_f.unlink(missing_ok=True)
                        except OSError:
                            pass
        except Exception as exc:
            print(f"Odoo AI köprü hatası: {exc}", file=sys.stderr, flush=True)
        time.sleep(0.08)


def _load_odoo_sandbox_creds() -> dict[str, str]:
    """projeler/odoo/.env dosyasından YALNIZCA 4 ODOO_* değişkenini okur (diğer sırlara dokunmaz)."""
    creds = jrc_odoo_rpc.parse_odoo_env(ODOO_ENV_FILE)
    if all(creds.get(k) for k in jrc_odoo_rpc.ODOO_KEYS):
        return {k: creds[k] for k in jrc_odoo_rpc.ODOO_KEYS}
    return {}


def _build_eretna_bwrap_cmd(
    cmd: list[str],
    addon_cwd: Path,
    report_path: Path | None = None,
) -> tuple[list[str], Path | None, Any]:
    """Odoo (#yapayzeka) işlerini yalnızca eretna_bizimhesap diziniyle sınırlayan bubblewrap sarmalayıcısı."""
    bwrap_bin = shutil.which("bwrap")
    if not bwrap_bin:
        return cmd, report_path, (lambda: None)

    sandbox_home = Path(tempfile.mkdtemp(prefix="jrc_eretna_sb_"))
    (sandbox_home / ".claude").mkdir(parents=True, exist_ok=True)
    home_dir = Path.home()
    claude_json = home_dir / ".claude.json"
    if claude_json.exists():
        try:
            shutil.copy2(claude_json, sandbox_home / ".claude.json")
        except OSError:
            pass

    odoo_creds = _load_odoo_sandbox_creds()
    if odoo_creds:
        creds_target = sandbox_home / ".odoo_creds.json"
        try:
            fd = os.open(str(creds_target), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as cf:
                json.dump(odoo_creds, cf, ensure_ascii=False)
            os.chmod(creds_target, 0o600)
        except OSError:
            pass

    sandbox_home_mount = "/home/efe/.sandbox_home"
    sandbox_report_path: Path | None = None

    bwrap_cmd: list[str] = [
        bwrap_bin,
        "--unshare-user", "--unshare-pid", "--unshare-uts", "--unshare-ipc", "--die-with-parent",
    ]
    for sys_dir in ("/usr", "/bin", "/lib", "/lib64", "/etc"):
        if Path(sys_dir).exists():
            bwrap_cmd.extend(["--ro-bind", sys_dir, sys_dir])
    resolve_dir = Path("/run/systemd/resolve")
    if resolve_dir.exists():
        bwrap_cmd.extend(["--ro-bind", str(resolve_dir), str(resolve_dir)])

    bwrap_cmd.extend([
        "--dev", "/dev",
        "--proc", "/proc",
        "--tmpfs", "/tmp",
        "--tmpfs", str(home_dir),
        "--bind", str(sandbox_home), sandbox_home_mount,
    ])

    creds_file = home_dir / ".claude" / ".credentials.json"
    if creds_file.exists():
        bwrap_cmd.extend(["--ro-bind", str(creds_file), f"{sandbox_home_mount}/.claude/.credentials.json"])

    if ODOO_RPC_SCRIPT.is_file():
        sb_bin_dir = sandbox_home / "bin"
        sb_bin_dir.mkdir(parents=True, exist_ok=True)
        (sb_bin_dir / "odoo_rpc").touch(exist_ok=True)
        bwrap_cmd.extend(["--ro-bind", str(ODOO_RPC_SCRIPT), f"{sandbox_home_mount}/bin/odoo_rpc"])

    for ro_sub in (".local/bin", ".local/share/claude", ".nvm"):
        src = home_dir / ro_sub
        if src.exists():
            bwrap_cmd.extend(["--ro-bind", str(src), str(src)])

    # Yerel Ollama yürütücüsü (jrc_ollama_agent.py) sandbox içinde de çalışabilsin.
    ollama_agent = Path(__file__).resolve().parent / "jrc_ollama_agent.py"
    if ollama_agent.is_file():
        bwrap_cmd.extend(["--ro-bind", str(ollama_agent), str(ollama_agent)])

    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.touch(exist_ok=True)
        sb_report = f"{sandbox_home_mount}/jrc_report.md"
        bwrap_cmd.extend(["--bind", str(report_path), sb_report])
        sandbox_report_path = Path(sb_report)

    host_path = os.environ.get("PATH") or "/usr/local/bin:/usr/bin:/bin"
    sandbox_path = f"{sandbox_home_mount}/bin:{host_path}"
    bwrap_cmd.extend([
        "--bind", str(addon_cwd), str(addon_cwd),
        "--setenv", "HOME", sandbox_home_mount,
        "--setenv", "PATH", sandbox_path,
        "--chdir", str(addon_cwd),
    ])
    bwrap_cmd.extend(cmd)

    def _cleanup() -> None:
        shutil.rmtree(sandbox_home, ignore_errors=True)

    return bwrap_cmd, sandbox_report_path, _cleanup


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
MAX_INTERRUPTED_RETRIES = 2


def _tail_ends_with_interrupted(text: str) -> bool:
    if not text:
        return False
    cleaned = _ANSI_ESCAPE_RE.sub("", text).replace("\r", "")
    lines = [ln.strip().lower() for ln in cleaned.splitlines() if ln.strip()]
    return any(ln == "error: interrupted" for ln in lines[-3:])


def _read_log_tail(log_path: Path, start_offset: int = 0, max_bytes: int = 4096) -> str:
    try:
        size = log_path.stat().st_size
        if size <= start_offset:
            return ""
        read_from = max(start_offset, size - max_bytes)
        with log_path.open("rb") as f:
            f.seek(read_from)
            return f.read(size - read_from).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _has_interrupted_error(tail: str, log_path: Path | None = None, log_offset: int = 0) -> bool:
    if _tail_ends_with_interrupted(tail):
        return True
    if log_path is not None:
        return _tail_ends_with_interrupted(_read_log_tail(log_path, start_offset=log_offset))
    return False


def run_worker(job_id: str) -> int:
    """Arka plan görev işçisi: jrc konsolunun run_agent akışıyla birebir aynı yoldan yürütür."""
    meta = _load_job_meta(job_id)
    if not meta:
        print(f"✗ İş kaydı bulunamadı: {job_id}", file=sys.stderr, flush=True)
        return 1

    task = str(meta.get("task") or "").strip()
    emir_no = meta.get("no") if isinstance(meta.get("no"), int) else None
    is_eretna = (
        meta.get("scope") == "eretna"
        or meta.get("user_id") is not None
        or bool(meta.get("source"))
    )
    allowed_uid = meta.get("user_id") if is_eretna and isinstance(meta.get("user_id"), int) else None
    if is_eretna:
        target_cwd = Path(os.path.expanduser(ODOO_AI_CWD)).resolve()
    else:
        target_cwd = Path(os.path.expanduser(str(meta.get("cwd") or DEFAULT_CWD))).resolve()

    raw_tool = str(meta.get("tool") or "").strip().lower()
    bwrap_available = bool(shutil.which("bwrap"))
    # Alt model ailesi yöneticiye göre: Opus → claude modelleri, Argon → agy modelleri.
    forced_tool: str | None = jrc_director.executor_tool()
    skip_perms = True
    extra_cli_args: list[str] | None = None
    if is_eretna:
        sys_prompt: str | None = ERETNA_SYSTEM_PROMPT
        if allowed_uid is not None:
            _ad = str(meta.get("user_name") or "personel")[:60]
            sys_prompt += " " + ERETNA_ARAYUZ_PROMPT.format(ad=_ad, uid=allowed_uid)
            sys_prompt += " " + ERETNA_CIHAZ_PROMPT.format(ad=_ad, uid=allowed_uid)
    else:
        sys_prompt = None

    dry_run = bool(meta.get("dry_run", False))
    emir_nums = jrc_context.extract_emir_numbers(task)
    emir_ctx = jrc_context.build_emir_context_block(task, allowed_user_id=allowed_uid) if emir_nums else ""

    # Hız: yönetici iş emrini jev kararını beklemeden, analizle paralel yazmaya başlar.
    prefetch = None if dry_run else jrc_director.start_prefetch(task, target_cwd, allowed_user_id=allowed_uid)
    try:
        print("⚡ Jev görev analizi yapılıyor..." + (" (yönetici iş emri paralel başladı)" if prefetch else ""), flush=True)
        decision = router.analyze_task_with_jev(
            task=task,
            cwd=target_cwd,
            forced_tool=forced_tool,
        )
        stream_cli_args = (
            ["--output-format", "stream-json", "--verbose"]
            if decision.get("tool") == "claude"
            else ["--output-format", "stream-json"]
        )
        worker_extra_args = list(extra_cli_args or []) + stream_cli_args
        cmd = router.build_cli_command(
            decision=decision,
            task=task,
            print_mode=True,
            skip_permissions=skip_perms,
            extra_args=worker_extra_args,
            allowed_user_id=allowed_uid,
            system_prompt=sys_prompt,
        )
        if _is_job_cancelled(job_id):
            if prefetch:
                prefetch.cancel()
            return 130
        meta["decision"] = decision
        meta["command"] = cmd
        if is_eretna:
            meta["scope"] = "eretna"
            meta["sandbox"] = "bwrap" if bwrap_available else "restricted_tools"
        _save_job_meta(job_id, meta)

        m = decision.get("metrics", {})
        director_active = jrc_director.active_for(decision)
        prefetch = jrc_director.resolve_prefetch(prefetch, decision)
        director_str = (
            f"açık ({jrc_director.director_label()})"
            if director_active
            else "atlandı / doğrudan yürütme"
        )
        cmd_preview = " ".join(
            repr(a[:60] + ("…" if len(a) > 60 else "")) if " " in a else a for a in cmd
        )
        emir_line = f"  ├─ Emir No       : emir{emir_no}\n" if emir_no else ""
        user_line = (
            f"  ├─ Kullanıcı     : {meta.get('user_name')} (uid={meta.get('user_id')})\n"
            if meta.get("user_name")
            else ""
        )
        scope_line = (
            f"  ├─ İzolasyon     : eretna ({'bwrap' if bwrap_available else 'restricted_tools'})\n"
            if is_eretna
            else ""
        )
        ref_line = (
            f"  ├─ Emir Bağlamı  : {', '.join(f'emir{n}' for n in emir_nums)} ({len(emir_ctx)} karakter)\n"
            if emir_nums
            else ""
        )
        cats_list = decision.get("categories") or jrc_context.classify_task_categories(task, cwd=target_cwd)
        cats_line = f"  ├─ Kategori Haf. : {', '.join(f'{c}_context_hafiza' for c in cats_list)} (son {jrc_context.CATEGORY_LAST_N} emir)\n"
        print(
            f"⚡ Jev Router [{decision.get('decision_model', '')} · {decision.get('latency_ms', 0)} ms]\n"
            f"{emir_line}"
            f"{user_line}"
            f"{scope_line}"
            f"  ├─ Araç & Model  : {decision['tool']} → {decision['model']} ({decision.get('label', '')})\n"
            f"  ├─ Efor & Risk   : effort={decision['effort']} | "
            f"karmaşıklık={m.get('complexity_level', '?')} ({m.get('complexity_score', 0)}) | "
            f"kritiklik={m.get('critical_probability', 0)}\n"
            f"  ├─ Yönetici      : {director_str}\n"
            f"{cats_line}"
            f"{ref_line}"
            f"  ├─ Çalışma Dizini: {target_cwd}\n"
            f"  └─ Komut         : {cmd_preview}\n",
            flush=True,
        )

        if dry_run:
            if _is_job_cancelled(job_id):
                return 130
            if emir_ctx:
                print(f"{emir_ctx}\n", flush=True)
            print("✓ Dry-run tamamlandı (komut çalıştırılmadı).", flush=True)
            if not _is_job_cancelled(job_id):
                meta["status"] = "done"
                meta["exit_code"] = 0
                meta["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                _save_job_meta(job_id, meta)
            return 0

        if _is_job_cancelled(job_id):
            if prefetch:
                prefetch.cancel()
            return 130

        # Görev öncesi .jrc_context.md ortak hafıza ve gate.jsonl defter kaydı
        try:
            jrc_context.record_task_and_sync(target_cwd, task, decision, no=emir_no)
            jrc_gate.record("jrc", decision, task)
        except Exception as exc:
            print(f"Hafıza/geçit güncellenirken uyarı: {exc}", file=sys.stderr, flush=True)

        os.chdir(target_cwd)

        try:
            import jrc_pdf
            fast_pdf = None if is_eretna else jrc_pdf.parse_fast_emir_pdf_request(task)
        except Exception:
            fast_pdf = None

        cmd_wrapper = (
            (lambda c, rp: _build_eretna_bwrap_cmd(c, target_cwd, report_path=rp))
            if (is_eretna and bwrap_available)
            else None
        )

        wt = jrc_director.job_timeout()
        log_path = _job_log_path(job_id)
        retries = 0
        rc = 1
        director_state_prev: dict[str, Any] = {}
        interrupted_detected = False

        if fast_pdf is not None:
            target_no, send_tg = fast_pdf
            print(
                f"⚡ Sıfır-LLM Hızlı PDF Kancası (jrc_pdf.py): emir{target_no} PDF raporu üretiliyor...\n",
                flush=True,
            )
            rc, tail, _ = jrc_pdf.run_fast_emir_pdf_cli(target_no, send_telegram=send_tg)
            print(tail, flush=True)
            director_active = False
        else:
            while True:
                try:
                    log_offset = log_path.stat().st_size
                except OSError:
                    log_offset = 0

                tail = ""
                user_cancelled = False
                if director_active:
                    can_retry_more = retries < MAX_INTERRUPTED_RETRIES
                    director_state: dict[str, Any] = {}

                    def _build_worker_cmd(brief: str | None) -> list[str]:
                        c = router.build_cli_command(
                            decision=decision,
                            task=task,
                            print_mode=True,
                            skip_permissions=skip_perms,
                            extra_args=worker_extra_args,
                            brief=brief,
                            allowed_user_id=allowed_uid,
                            system_prompt=sys_prompt,
                        )
                        meta["decision"] = decision
                        meta["command"] = c
                        _save_job_meta(job_id, meta)
                        return c

                    rc = jrc_director.run(
                        task,
                        decision,
                        target_cwd,
                        True,
                        _build_worker_cmd,
                        prefetch=prefetch if retries == 0 else None,
                        allowed_user_id=allowed_uid,
                        cmd_wrapper=cmd_wrapper,
                        timeout_s=wt,
                        resume_session=director_state_prev.get("session") if retries > 0 else None,
                        reuse_work_order=director_state_prev.get("work_order") if retries > 0 else None,
                        skip_note_if=lambda _rc, _tail: (
                            _is_job_cancelled(job_id)
                            or (can_retry_more and _rc != 124 and _has_interrupted_error(_tail, log_path, log_offset))
                        ),
                        state_out=director_state,
                    )
                    tail = str(director_state.get("tail") or "")
                    user_cancelled = bool(director_state.get("user_cancelled"))
                else:
                    if cmd_wrapper is not None:
                        wrapped_cmd, _, cleanup_fn = cmd_wrapper(cmd, None)
                        try:
                            rc, tail, _ = jrc_director.run_cmd_with_timeout(
                                wrapped_cmd, target_cwd, capture=True, timeout_s=wt, stdin=subprocess.DEVNULL
                            )
                        finally:
                            cleanup_fn()
                    else:
                        rc, tail, _ = jrc_director.run_cmd_with_timeout(
                            cmd, target_cwd, capture=True, timeout_s=wt, stdin=subprocess.DEVNULL
                        )

                if _is_job_cancelled(job_id):
                    break

                interrupted_detected = (
                    not user_cancelled
                    and rc != 124
                    and _has_interrupted_error(tail, log_path, log_offset)
                )
                if interrupted_detected and retries < MAX_INTERRUPTED_RETRIES:
                    retries += 1
                    if not _is_job_cancelled(job_id):
                        meta["retries"] = retries
                        _save_job_meta(job_id, meta)
                    else:
                        break
                    if director_active:
                        director_state_prev = dict(director_state)
                    print(
                        f"\n↻ error: interrupted algılandı, emir yeniden deneniyor ({retries}/{MAX_INTERRUPTED_RETRIES})\n",
                        flush=True,
                    )
                    continue
                break

        jrc._refresh_tokens_bg()
        if _is_job_cancelled(job_id):
            return 130

        if not director_active:
            try:
                raw_log_str = log_path.read_bytes().decode("utf-8", errors="replace") if log_path.exists() else tail
                sum_txt = summarize_result(
                    raw_log_str,
                    dry_run=False,
                    status="done" if (rc == 0 and not interrupted_detected) else "error",
                    max_lines=3,
                )
                combined_res = f"{tail}\n{sum_txt}" if sum_txt else tail
                rec_info = jrc_context.record_order_result(
                    target_cwd,
                    task=task,
                    result_text=combined_res,
                    categories=decision.get("categories"),
                    no=emir_no,
                )
                meta["categories"] = rec_info.get("categories")
                meta["result_note"] = rec_info.get("note")
                print(
                    f"\n🧠 Hafıza Notu ({', '.join(f'{c}_context_hafiza' for c in rec_info['categories'])} & context_hafiza): "
                    f"{rec_info['note']}",
                    flush=True,
                )
            except Exception as exc:
                print(f"\n⚠️ Kategori hafıza notu yazılamadı: {exc}", file=sys.stderr, flush=True)

        try:
            jrc_context.sync_workspace_memory(target_cwd)
            print("\n✓ Ajan oturumu tamamlandı. .jrc_context.md hafızası güncellendi.", flush=True)
        except Exception:
            pass

        if _is_job_cancelled(job_id):
            return 130
        if retries > 0:
            meta["retries"] = retries
        meta["status"] = "done" if (rc == 0 and not interrupted_detected) else "error"
        meta["exit_code"] = int(rc)
        meta["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _save_job_meta(job_id, meta)
        return 1 if (rc == 0 and interrupted_detected) else int(rc)

    except Exception as exc:
        if prefetch:
            prefetch.cancel()
        if _is_job_cancelled(job_id):
            return 130
        print(f"\n✗ Görev yürütme hatası: {exc}", file=sys.stderr, flush=True)
        meta["status"] = "error"
        meta["exit_code"] = 1
        meta["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _save_job_meta(job_id, meta)
        return 1


_NOTIF_HEADER_RE = re.compile(
    r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] \[([^\]]+)\] (CEVAP|HATA) \(([^)]+)\)(?: \[belge: ([^\]]+)\])?:\s*$"
)
_NOTIF_SECRET_RE = re.compile(r"((?:şifre|sifre|parola|password)\s*[:=]\s*)(\S+)", re.I)
_NOTIF_BELGE_RE = re.compile(r"\[belge: ([^\]\r\n]+)\]")
_NOTIF_WHITELIST_LOCK = threading.Lock()
_NOTIF_WHITELIST_CACHE: dict[str, Any] = {"sig": None, "paths": set()}


def _mask_notif_secrets(text: str) -> str:
    return _NOTIF_SECRET_RE.sub(lambda m: m.group(1) + "••••••", text)


def _load_telegram_user_map() -> dict[str, int]:
    """`kullanici_kayit.chat_id_bul` ile aynı eşlemeyi (username -> chat_id) okur."""
    try:
        raw = json.loads(TELEGRAM_USERS_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k).lstrip("@").lower(): int(v) for k, v in raw.items()}
    except (OSError, ValueError, TypeError):
        pass
    return {}


def _is_user_recipient(recipient: str, user_map: dict[str, int]) -> bool:
    """Alıcı bilgisinin hedef kullanıcıya (chat_id 900224672) ait olup olmadığını kontrol eder."""
    clean = (recipient or "").strip().lstrip("@").lower()
    if not clean:
        return False
    if clean == str(NOTIF_TARGET_CHAT_ID):
        return True
    return user_map.get(clean) == NOTIF_TARGET_CHAT_ID


def _make_notif_item(
    *,
    source: str,
    time_str: str,
    ts: float,
    bot: str,
    kind: str,
    recipient: str,
    text: str,
    attachment: str | None = None,
    service: str | None = None,
) -> dict[str, Any]:
    clean_text = _mask_notif_secrets((text or "").strip())
    att_clean = attachment.strip() if attachment else None
    att_ext = os.path.splitext(att_clean)[1].lower() if att_clean else None
    att_exists = bool(att_clean and os.path.isfile(os.path.realpath(att_clean)))
    service_name = (service or "").strip()
    if not service_name:
        if source == "hermes":
            service_name = "Hermes"
        else:
            service_name = (bot or source or "bilinmeyen").strip()
    digest = hashlib.sha1(
        f"{source}|{time_str}|{bot}|{recipient}|{clean_text[:80]}|{att_clean or ''}".encode("utf-8", errors="ignore")
    ).hexdigest()[:16]
    return {
        "id": digest,
        "source": source,
        "service": service_name,
        "time": time_str,
        "ts": ts,
        "bot": bot,
        "kind": kind,
        "recipient": recipient,
        "text": clean_text,
        "attachment": att_clean,
        "attachment_name": os.path.basename(att_clean) if att_clean else None,
        "attachment_ext": att_ext,
        "attachment_is_image": att_ext in IMAGE_MIME_TYPES if att_ext else False,
        "attachment_exists": att_exists,
    }


def _parse_ajancevaplari_tail(
    limit: int = 120,
    scope: str = "mine",
    bot_filter: str = "",
    user_map: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """`ajancevaplari.txt` dosyasının sonundan okuyarak kayıtları ayrıştırır."""
    if not AJANCEVAPLARI_FILE.is_file():
        return []
    if user_map is None:
        user_map = _load_telegram_user_map()
    try:
        size = AJANCEVAPLARI_FILE.stat().st_size
        # Sondan yeterli bayt oku; filtre/tüm alıcılar için geniş tampon al
        read_bytes = min(size, max(512_000, limit * 5_000))
        with AJANCEVAPLARI_FILE.open("rb") as fh:
            if size > read_bytes:
                fh.seek(size - read_bytes)
            raw = fh.read()
        content = raw.decode("utf-8", errors="ignore").replace("\r\n", "\n")
    except OSError:
        return []

    lines = content.split("\n")
    # İlk tam başlık satırına kadar kısmi başlangıcı atla
    start_idx = 0
    if size > read_bytes:
        for i, ln in enumerate(lines):
            if _NOTIF_HEADER_RE.match(ln):
                start_idx = i
                break
        else:
            return []

    items: list[dict[str, Any]] = []
    cur_header: tuple[str, str, str, str, str | None] | None = None
    cur_body: list[str] = []

    def _flush() -> None:
        if cur_header is None:
            return
        t_str, bot_name, kind, recip, att = cur_header
        if scope != "all" and not _is_user_recipient(recip, user_map):
            return
        if bot_filter and bot_name.lower() != bot_filter.lower():
            return
        try:
            ts_val = datetime.strptime(t_str, "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            ts_val = 0.0
        body_txt = "\n".join(cur_body).strip()
        items.append(
            _make_notif_item(
                source="defter",
                time_str=t_str,
                ts=ts_val,
                bot=bot_name,
                kind=kind,
                recipient=recip,
                text=body_txt,
                attachment=att,
            )
        )

    for ln in lines[start_idx:]:
        m = _NOTIF_HEADER_RE.match(ln)
        if m:
            _flush()
            cur_header = (m.group(1), m.group(2).strip(), m.group(3), m.group(4).strip(), m.group(5))
            cur_body = []
        elif cur_header is not None:
            cur_body.append(ln)
    _flush()

    items.reverse()
    return items[:limit]


def _read_hermes_notifs(limit: int = 40) -> list[dict[str, Any]]:
    """Hermes (`~/.hermes/state.db`) üzerinden Telegram'a giden doğrudan yanıtları okur (salt okunur)."""
    if not HERMES_STATE_DB.is_file():
        return []
    out: list[dict[str, Any]] = []
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{HERMES_STATE_DB}?mode=ro", uri=True, timeout=1.0)
        rows = conn.execute(
            """
            SELECT m.timestamp, m.content
            FROM messages m
            JOIN sessions s ON m.session_id = s.id
            WHERE s.source = 'telegram'
              AND s.chat_id = ?
              AND m.role = 'assistant'
              AND m.content IS NOT NULL
              AND m.content != ''
            ORDER BY m.timestamp DESC
            LIMIT ?
            """,
            (str(NOTIF_TARGET_CHAT_ID), max(limit * 2, 40)),
        ).fetchall()
        for ts_val, content in rows:
            clean = (content or "").strip()
            if not clean or clean == "Your request was not processed. Send it again if you still want me to carry it out.":
                continue
            ts_sec = float(ts_val) / 1000.0 if float(ts_val) > 1e12 else float(ts_val)
            t_str = datetime.fromtimestamp(ts_sec).strftime("%Y-%m-%d %H:%M:%S")
            out.append(
                _make_notif_item(
                    source="hermes",
                    time_str=t_str,
                    ts=ts_sec,
                    bot="hermes",
                    kind="CEVAP",
                    recipient="@mustafaulker34",
                    text=clean,
                    service="Hermes",
                )
            )
            if len(out) >= limit:
                break
    except Exception:
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return out


_TALEP_HEADER_RE = re.compile(
    r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] Gönderen: (.*?) \(@([^)]*)\) \| (?:Dosya: (.+?) \| )?Talep: ?(.*)$"
)


def _read_eretnabot_inbound(limit: int = 60, scope: str = "mine", user_map: dict[str, int] | None = None) -> list[dict[str, Any]]:
    """eretnabot'a Telegram'dan YAZILAN mesajları (`telegramtalepler.txt`) okur (salt okunur).

    scope=mine → yalnız hedef kullanıcının (900224672) yazdıkları; scope=all → herkesin yazdıkları."""
    if not ERETNABOT_TALEP_FILE.is_file():
        return []
    if user_map is None:
        user_map = _load_telegram_user_map()
    try:
        size = ERETNABOT_TALEP_FILE.stat().st_size
        read_bytes = min(size, max(256_000, limit * 4_000))
        with ERETNABOT_TALEP_FILE.open("rb") as fh:
            if size > read_bytes:
                fh.seek(size - read_bytes)
            raw = fh.read()
        lines = raw.decode("utf-8", errors="ignore").replace("\r\n", "\n").split("\n")
    except OSError:
        return []

    kayitlar: list[list[Any]] = []  # [zaman, ad, kullanıcı, dosya, metin_satırları]
    for ln in lines:
        m = _TALEP_HEADER_RE.match(ln)
        if m:
            kayitlar.append([m.group(1), m.group(2).strip(), m.group(3).strip(), (m.group(4) or "").strip() or None, [m.group(5)]])
        elif kayitlar:
            kayitlar[-1][4].append(ln)  # çok satırlı mesajın devamı

    out: list[dict[str, Any]] = []
    for t_str, ad, kullanici, dosya, metin in reversed(kayitlar):
        if scope != "all" and not _is_user_recipient(kullanici, user_map):
            continue
        try:
            ts_val = datetime.strptime(t_str, "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            continue
        out.append(
            _make_notif_item(
                source="eretnabot_gelen",
                time_str=t_str,
                ts=ts_val,
                bot="eretnabot",
                kind="GELEN",
                recipient=f"{ad} (@{kullanici}) → eretnabot",
                text="\n".join(metin).strip(),
                attachment=dosya,
                service="eretnabot · yazılan",
            )
        )
        if len(out) >= limit:
            break
    return out


def _list_notifications(limit: int = 100, scope: str = "mine", bot_filter: str = "") -> dict[str, Any]:
    limit = max(1, min(int(limit or 100), 300))
    user_map = _load_telegram_user_map()
    all_items: list[dict[str, Any]] = []
    all_items.extend(_parse_ajancevaplari_tail(limit=limit, scope=scope, bot_filter="", user_map=user_map))
    all_items.extend(_read_eretnabot_inbound(limit=min(limit, 60), scope=scope, user_map=user_map))
    if scope != "all":
        all_items.extend(_read_hermes_notifs(limit=min(limit, 60)))

    bots_seen = sorted({it["bot"] for it in all_items if it.get("bot")})
    if bot_filter:
        bf_low = bot_filter.strip().lower()
        filtered = [it for it in all_items if (it.get("bot") or "").lower() == bf_low]
    else:
        filtered = all_items

    filtered.sort(key=lambda x: x.get("ts", 0.0), reverse=True)
    return {
        "ok": True,
        "notifications": filtered[:limit],
        "bots": bots_seen,
        "total": len(filtered[:limit]),
        "scope": scope,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def _notif_allowed_attachments() -> set[str]:
    """Defterde (`ajancevaplari.txt`) geçen belge yollarının gerçek (realpath) beyaz listesini döndürür."""
    if not AJANCEVAPLARI_FILE.is_file():
        return set()
    try:
        st = AJANCEVAPLARI_FILE.stat()
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return set()

    with _NOTIF_WHITELIST_LOCK:
        if _NOTIF_WHITELIST_CACHE["sig"] == sig:
            return _NOTIF_WHITELIST_CACHE["paths"]
        try:
            text = AJANCEVAPLARI_FILE.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return set()
        paths = {os.path.realpath(m.strip()) for m in _NOTIF_BELGE_RE.findall(text) if m.strip()}
        _NOTIF_WHITELIST_CACHE["sig"] = sig
        _NOTIF_WHITELIST_CACHE["paths"] = paths
        return paths


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="tr">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>JRC Web Konsolu — Jev Router</title>
  <link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Crect width='64' height='64' rx='14' fill='%230d1117' stroke='%2330363d' stroke-width='2'/%3E%3Ctext x='50%25' y='52%25' dominant-baseline='central' text-anchor='middle' font-family='system-ui,-apple-system,sans-serif' font-weight='800' font-size='42' fill='%2358a6ff'%3EJ%3C/text%3E%3C/svg%3E" />
  <style>
    :root {
      --bg: #0d1117;
      --panel: #161b22;
      --panel-alt: #1c2128;
      --border: #30363d;
      --text: #e6edf3;
      --muted: #8b949e;
      --accent: #58a6ff;
      --green: #3fb950;
      --yellow: #d29922;
      --red: #f85149;
      --purple: #bc8cff;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }
    .wrap {
      max-width: none;
      margin: 0 auto;
      padding: 20px 16px 48px;
    }
    header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 12px;
      padding-bottom: 14px;
      border-bottom: 1px solid var(--border);
      margin-bottom: 18px;
    }
    header h1 {
      margin: 0;
      font-size: 20px;
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .sub {
      color: var(--muted);
      font-size: 13px;
    }
    .badge {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      padding: 3px 9px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 600;
      border: 1px solid var(--border);
      background: var(--panel-alt);
    }
    .badge.green { color: var(--green); border-color: rgba(63,185,80,0.4); }
    .badge.cyan { color: var(--accent); border-color: rgba(88,166,255,0.4); }
    .badge.yellow { color: var(--yellow); border-color: rgba(210,153,34,0.4); }
    .badge.red { color: var(--red); border-color: rgba(248,81,73,0.4); }
    .badge.purple { color: var(--purple); border-color: rgba(188,140,255,0.4); }
    .grid {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 18px;
      align-items: start;
    }
    @media (max-width: 860px) {
      .grid { grid-template-columns: 1fr; }
    }
    .card {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 16px;
      margin-bottom: 16px;
      min-width: 0;
    }
    label {
      display: block;
      font-size: 13px;
      font-weight: 600;
      margin-bottom: 6px;
      color: var(--text);
    }
    .prompt-live-dot {
      display: inline-block;
      width: 9px;
      height: 9px;
      border-radius: 50%;
      background: #22c55e;
      margin-right: 7px;
      vertical-align: middle;
      box-shadow: 0 0 0 0 rgba(34, 197, 94, 0.7);
      animation: promptLivePulseGreen 1.8s infinite;
    }
    .prompt-live-dot.error {
      background: #ef4444;
      box-shadow: 0 0 0 0 rgba(239, 68, 68, 0.75);
      animation: promptLivePulseRed 1.4s infinite;
    }
    @keyframes promptLivePulseGreen {
      0% { box-shadow: 0 0 0 0 rgba(34, 197, 94, 0.7); }
      70% { box-shadow: 0 0 0 6px rgba(34, 197, 94, 0); }
      100% { box-shadow: 0 0 0 0 rgba(34, 197, 94, 0); }
    }
    @keyframes promptLivePulseRed {
      0% { box-shadow: 0 0 0 0 rgba(239, 68, 68, 0.75); }
      70% { box-shadow: 0 0 0 6px rgba(239, 68, 68, 0); }
      100% { box-shadow: 0 0 0 0 rgba(239, 68, 68, 0); }
    }
    textarea, input[type="text"], input[type="search"], select {
      width: 100%;
      background: var(--bg);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 10px 12px;
      font-size: 14px;
      font-family: inherit;
      outline: none;
    }
    textarea:focus, input[type="text"]:focus, input[type="search"]:focus, select:focus {
      border-color: var(--accent);
    }
    .job-search-wrap {
      position: relative;
      width: 100%;
      margin-bottom: 10px;
    }
    #jobSearch {
      padding: 7px 28px 7px 10px;
      font-size: 12.5px;
      background: var(--panel-alt);
    }
    #jobSearch::-webkit-search-cancel-button {
      -webkit-appearance: none;
      appearance: none;
    }
    #jobSearchClear {
      position: absolute;
      right: 6px;
      top: 50%;
      transform: translateY(-50%);
      background: transparent;
      border: none;
      color: var(--muted);
      font-size: 13px;
      line-height: 1;
      padding: 2px 5px;
      cursor: pointer;
      display: none;
    }
    #jobSearchClear:hover {
      color: var(--text);
    }
    textarea {
      min-height: 220px;
      resize: vertical;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }
    .row {
      display: grid;
      grid-template-columns: 1fr;
      gap: 12px;
      margin-top: 12px;
    }
    @media (max-width: 580px) {
      .row { grid-template-columns: 1fr; }
    }
    .chips {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      margin-top: 6px;
    }
    .chip {
      font-size: 11px;
      padding: 2px 8px;
      border-radius: 6px;
      background: var(--panel-alt);
      border: 1px solid var(--border);
      color: var(--muted);
      cursor: pointer;
      user-select: none;
    }
    .chip:hover { color: var(--text); border-color: var(--accent); }
    .chip.active {
      background: rgba(88, 166, 255, 0.16);
      border-color: var(--accent);
      color: var(--accent);
      font-weight: 600;
    }
    .chip.danger {
      color: var(--red);
      border-color: rgba(248, 81, 73, 0.45);
      background: rgba(248, 81, 73, 0.08);
    }
    .chip.danger:hover {
      background: rgba(248, 81, 73, 0.22);
      border-color: var(--red);
      color: #fff;
    }
    .btn-danger-sm {
      background: rgba(248, 81, 73, 0.16);
      color: var(--red);
      border: 1px solid rgba(248, 81, 73, 0.55);
      border-radius: 7px;
      padding: 4px 11px;
      font-size: 12.5px;
      font-weight: 700;
      font-family: inherit;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 5px;
      transition: all 0.15s ease;
    }
    .btn-danger-sm:hover {
      background: var(--red);
      color: #fff;
      border-color: var(--red);
    }
    .btn-danger-sm:disabled {
      opacity: 0.55;
      cursor: not-allowed;
    }
    .btn-warn-sm {
      background: rgba(210, 153, 34, 0.14);
      color: var(--yellow);
      border: 1px solid rgba(210, 153, 34, 0.5);
      border-radius: 7px;
      padding: 4px 11px;
      font-size: 12.5px;
      font-weight: 600;
      font-family: inherit;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 5px;
      transition: all 0.15s ease;
    }
    .btn-warn-sm:hover {
      background: rgba(248, 81, 73, 0.16);
      color: var(--red);
      border-color: rgba(248, 81, 73, 0.55);
    }
    .btn-warn-sm:disabled {
      opacity: 0.55;
      cursor: not-allowed;
    }
    .actions {
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 12px;
      margin-top: 14px;
    }
    .check-label {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      font-size: 13px;
      font-weight: 500;
      cursor: pointer;
      margin: 0;
    }
    button.primary {
      background: #238636;
      color: #fff;
      border: 1px solid rgba(240,246,252,0.1);
      border-radius: 8px;
      padding: 9px 18px;
      font-size: 14px;
      font-weight: 600;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 8px;
    }
    button.primary:hover { background: #2ea043; }
    button.primary:disabled { opacity: 0.55; cursor: not-allowed; }
    button.secondary {
      background: var(--panel-alt);
      color: var(--muted);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 9px 14px;
      font-size: 14px;
      font-weight: 600;
      font-family: inherit;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 6px;
    }
    button.secondary:hover { color: var(--red); border-color: rgba(248,81,73,0.45); background: rgba(248,81,73,0.08); }
    .decision-box {
      display: none;
      background: var(--panel-alt);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 12px;
      margin-bottom: 12px;
      font-size: 13px;
    }
    .decision-grid {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
    }
    pre#output {
      margin: 0;
      background: #090d11;
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 12px;
      min-height: 780px;
      max-height: 1620px;
      overflow: auto;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 12.5px;
      line-height: 1.45;
      white-space: pre-wrap;
      word-break: break-word;
      color: #d0d7de;
    }
    .job-list {
      display: flex;
      flex-direction: column;
      gap: 8px;
      max-height: calc(100vh - 200px);
      overflow-y: auto;
    }
    .job-item {
      padding: 9px 10px;
      border-radius: 8px;
      background: var(--panel-alt);
      border: 1px solid var(--border);
      cursor: pointer;
      font-size: 12.5px;
    }
    .job-item:hover, .job-item.active {
      border-color: var(--accent);
    }
    .job-item .job-task {
      font-weight: 600;
      color: var(--text);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      margin-bottom: 4px;
    }
    .job-item .job-meta {
      display: flex;
      justify-content: space-between;
      color: var(--muted);
      font-size: 11px;
    }
    .emir-tag {
      display: inline-block;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 11px;
      font-weight: 700;
      padding: 1px 6px;
      margin-right: 6px;
      border-radius: 5px;
      background: rgba(88, 166, 255, 0.16);
      color: var(--accent);
      border: 1px solid rgba(88, 166, 255, 0.35);
      vertical-align: baseline;
    }
    .col-mid {
      min-width: 0;
    }
    .res-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      margin-bottom: 10px;
    }
    .res-task {
      font-size: 13px;
      font-weight: 600;
      color: var(--text);
      background: var(--panel-alt);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 8px 10px;
      margin-bottom: 8px;
      white-space: pre-wrap;
      word-break: break-word;
      max-height: 96px;
      overflow-y: auto;
    }
    .res-attachments {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      align-items: center;
      margin-bottom: 8px;
    }
    .res-att-chip {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      background: var(--panel-alt);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 4px 8px;
      max-width: 100%;
    }
    .res-att-chip:hover {
      border-color: #58a6ff;
    }
    .res-att-link {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      color: #58a6ff;
      text-decoration: none;
      font-size: 12px;
      font-weight: 500;
      word-break: break-all;
    }
    .res-att-link:hover {
      text-decoration: underline;
    }
    .res-att-thumb {
      width: 28px;
      height: 28px;
      object-fit: cover;
      border-radius: 4px;
      border: 1px solid var(--border);
      flex-shrink: 0;
    }
    .res-att-dl {
      color: var(--muted, #8b949e);
      text-decoration: none;
      font-size: 12px;
      padding: 0 2px;
      flex-shrink: 0;
    }
    .res-att-dl:hover {
      color: #58a6ff;
    }
    .res-meta {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      align-items: center;
      margin-bottom: 10px;
    }
    .res-body {
      background: #090d11;
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 10px 12px;
      max-height: 1560px;
      overflow-y: auto;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 12.5px;
      line-height: 1.5;
    }
    .res-line a { color: #58a6ff; text-decoration: underline; word-break: break-all; }
    .res-line {
      white-space: pre-wrap;
      word-break: break-word;
      padding: 1px 6px;
      border-radius: 4px;
      color: var(--text);
    }
    .res-line.res-empty {
      min-height: 8px;
      padding: 0;
    }
    .res-line.res-green {
      color: var(--green);
      background: rgba(63, 185, 80, 0.08);
      border-left: 2px solid var(--green);
    }
    .res-line.res-red {
      color: var(--red);
      background: rgba(248, 81, 73, 0.1);
      border-left: 2px solid var(--red);
    }
    .res-line.res-yellow {
      color: var(--yellow);
      background: rgba(210, 153, 34, 0.08);
      border-left: 2px solid var(--yellow);
    }
    .res-line.res-muted {
      color: var(--muted);
    }
      .res-line.res-heading {
      color: var(--accent);
      font-weight: 600;
      margin-top: 4px;
    }
    .res-gallery {
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      margin-top: 10px;
    }
    .res-thumb-card {
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 6px;
      width: 154px;
      padding: 7px;
      background: var(--panel-alt);
      border: 1px solid var(--border);
      border-radius: 8px;
      cursor: zoom-in;
      color: var(--text);
      font-family: inherit;
      transition: border-color 0.15s, transform 0.15s;
    }
    .res-thumb-card:hover {
      border-color: var(--accent);
      transform: translateY(-1px);
    }
    .res-thumb-img {
      width: 100%;
      height: 168px;
      object-fit: cover;
      border-radius: 5px;
      background: #090d11;
      display: block;
    }
    .res-thumb-cap {
      width: 100%;
      font-size: 11px;
      color: var(--muted);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      text-align: center;
    }
    .res-files {
      display: flex;
      flex-direction: column;
      gap: 8px;
      margin-top: 10px;
    }
    .res-file-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 8px 10px;
      background: var(--panel-alt);
      border: 1px solid var(--border);
      border-radius: 8px;
      transition: border-color 0.15s;
    }
    .res-file-row:hover {
      border-color: var(--accent);
    }
    .res-file-name {
      font-size: 12.5px;
      color: var(--text);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      min-width: 0;
      flex: 1;
    }
    .res-file-actions {
      display: flex;
      align-items: center;
      gap: 6px;
      flex-shrink: 0;
    }
    .res-file-btn {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      padding: 4px 10px;
      font-size: 12px;
      font-weight: 600;
      color: var(--text);
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 6px;
      text-decoration: none;
      transition: border-color 0.15s, color 0.15s, background 0.15s;
    }
    .res-file-btn:hover {
      border-color: var(--accent);
      color: var(--accent);
    }
    .res-file-btn.primary {
      color: var(--accent);
      border-color: rgba(88, 166, 255, 0.4);
      background: rgba(88, 166, 255, 0.08);
    }
    .res-file-btn.primary:hover {
      background: rgba(88, 166, 255, 0.16);
      border-color: var(--accent);
    }
    .res-audios {
      display: flex;
      flex-direction: column;
      gap: 8px;
      margin-top: 10px;
    }
    .res-audio-card {
      display: flex;
      flex-direction: column;
      gap: 6px;
      padding: 8px 10px;
      background: var(--panel-alt);
      border: 1px solid var(--border);
      border-radius: 8px;
    }
    .res-audio-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
    }
    .res-audio-player {
      width: 100%;
      height: 36px;
      outline: none;
    }
    .res-videos {
      display: flex;
      flex-direction: column;
      gap: 10px;
      margin-top: 10px;
    }
    .res-video-card {
      display: flex;
      flex-direction: column;
      gap: 8px;
      padding: 10px;
      background: var(--panel-alt);
      border: 1px solid var(--border);
      border-radius: 8px;
      transition: border-color 0.15s;
    }
    .res-video-card:hover {
      border-color: var(--accent);
    }
    .res-video-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
    }
    .res-video-player {
      width: 100%;
      max-height: 360px;
      border-radius: 6px;
      background: #090d11;
      border: 1px solid rgba(48, 54, 61, 0.7);
      display: block;
    }
    .img-lightbox {
      position: fixed;
      inset: 0;
      z-index: 9999;
      background: rgba(5, 8, 13, 0.9);
      backdrop-filter: blur(4px);
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      gap: 10px;
      padding: 24px;
      cursor: zoom-out;
    }
    .img-lightbox-close {
      position: fixed;
      top: 16px;
      right: 20px;
      background: var(--panel);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 6px 12px;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
      font-family: inherit;
    }
    .img-lightbox-close:hover {
      border-color: var(--accent);
    }
    .img-lightbox-img {
      max-width: min(92vw, 1100px);
      max-height: calc(100vh - 96px);
      object-fit: contain;
      border-radius: 10px;
      border: 1px solid var(--border);
      box-shadow: 0 18px 50px rgba(0, 0, 0, 0.7);
      cursor: default;
      background: #090d11;
    }
    .img-lightbox-cap {
      max-width: 90vw;
      font-size: 12px;
      color: var(--muted);
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      cursor: default;
    }
    /* Sekme navigasyonu ve Token Harcama paneli */
    .nav-tabs {
      display: inline-flex;
      gap: 6px;
      background: var(--panel);
      padding: 4px;
      border-radius: 10px;
      border: 1px solid var(--border);
    }
    .nav-tab {
      background: transparent;
      color: var(--muted);
      border: 1px solid transparent;
      border-radius: 7px;
      padding: 6px 14px;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-family: inherit;
    }
    .nav-tab:hover {
      color: var(--text);
    }
    .nav-tab.active {
      background: var(--panel-alt);
      color: var(--text);
      border-color: var(--accent);
    }
    /* Cron Takvimi Paneli */
    .cron-subtabs {
      display: inline-flex;
      gap: 6px;
      flex-wrap: wrap;
    }
    .cron-subtab {
      background: var(--panel-alt);
      color: var(--muted);
      border: 1px solid var(--border);
      border-radius: 7px;
      padding: 5px 12px;
      font-size: 12.5px;
      font-weight: 600;
      cursor: pointer;
      font-family: inherit;
    }
    .cron-subtab:hover { color: var(--text); border-color: var(--muted); }
    .cron-subtab.active {
      background: rgba(88, 166, 255, 0.16);
      color: var(--text);
      border-color: var(--accent);
    }
    .cron-hours-grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(380px, 1fr));
      gap: 12px;
    }
    .cron-hour-card {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 12px 14px;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .cron-hour-card.current {
      border-color: var(--accent);
      box-shadow: 0 0 0 1px rgba(88, 166, 255, 0.25);
    }
    .cron-hour-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      border-bottom: 1px solid var(--border);
      padding-bottom: 6px;
    }
    .cron-hour-title {
      font-weight: 700;
      font-size: 13.5px;
      color: var(--text);
    }
    .cron-item-list {
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .cron-item {
      display: flex;
      align-items: flex-start;
      gap: 9px;
      padding: 6px 8px;
      border-radius: 7px;
      background: var(--panel-alt);
      font-size: 12.5px;
      line-height: 1.4;
    }
    .cron-time {
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-weight: 700;
      color: var(--accent);
      white-space: nowrap;
      font-size: 12px;
      padding-top: 1px;
    }
    .cron-desc {
      color: var(--text);
      flex: 1;
      min-width: 0;
    }
    .cron-meta {
      font-size: 11px;
      color: var(--muted);
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      margin-top: 2px;
      word-break: break-all;
    }
    .cron-jobs-box {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin-bottom: 12px;
    }
    .cron-job-pill {
      background: var(--panel-alt);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 6px 10px;
      font-size: 12px;
      color: var(--text);
    }
    .cron-job-pill code {
      color: var(--accent);
      font-size: 11px;
      margin-right: 6px;
    }
    .fast-toggle {
      background: rgba(139, 148, 158, 0.12);
      color: var(--muted);
      border: 1px solid var(--border);
      border-radius: 7px;
      padding: 6px 12px;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-family: inherit;
      transition: all 0.15s ease;
    }
    .fast-toggle:hover {
      color: var(--text);
      border-color: var(--muted);
    }
    .fast-toggle.on {
      background: rgba(63, 185, 80, 0.14);
      color: var(--green);
      border-color: rgba(63, 185, 80, 0.45);
    }
    .fast-toggle.on:hover {
      background: rgba(63, 185, 80, 0.22);
      border-color: var(--green);
    }
    .tk-donem, .tk-olcu {
      display: inline-flex;
      gap: 5px;
      flex-wrap: wrap;
    }
    .tk-donem button, .tk-olcu button {
      border: 1px solid var(--border);
      background: var(--panel-alt);
      color: var(--muted);
      font-weight: 600;
      font-size: 12px;
      padding: 5px 11px;
      border-radius: 7px;
      cursor: pointer;
      font-family: inherit;
    }
    .tk-donem button:hover, .tk-olcu button:hover {
      color: var(--text);
      border-color: var(--accent);
    }
    .tk-donem button.aktif, .tk-olcu button.aktif {
      background: rgba(88, 166, 255, 0.16);
      border-color: var(--accent);
      color: var(--accent);
    }
    .tk-kpi {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(165px, 1fr));
      gap: 10px;
      margin-bottom: 14px;
    }
    .tk-kpi .kutu {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 11px 14px;
      display: flex;
      flex-direction: column;
      gap: 2px;
    }
    .tk-kpi .kutu small {
      color: var(--muted);
      font-size: 12px;
      font-weight: 500;
    }
    .tk-kpi .kutu b {
      font-size: 21px;
      color: var(--text);
      font-variant-numeric: tabular-nums;
    }
    .tk-motorlar {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
      gap: 10px;
      margin-bottom: 14px;
    }
    .tk-motor {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 12px 14px;
    }
    .tk-motor h4 {
      margin: 0 0 4px;
      font-size: 13px;
      color: var(--muted);
      display: flex;
      justify-content: space-between;
      gap: 8px;
    }
    .tk-motor b {
      font-size: 22px;
      color: var(--text);
      display: block;
      font-variant-numeric: tabular-nums;
    }
    .tk-motor small {
      color: var(--muted);
      font-size: 12px;
    }
    .tk-pay {
      height: 6px;
      background: var(--bg);
      border-radius: 3px;
      overflow: hidden;
      margin: 6px 0 4px;
    }
    .tk-pay i {
      display: block;
      height: 100%;
      background: var(--accent);
      border-radius: 3px;
    }
    .tk-card-head {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      margin-bottom: 10px;
    }
    .tk-card-head h3 {
      margin: 0;
      font-size: 14px;
      color: var(--text);
    }
    .tk-kaydir {
      overflow-x: auto;
    }
    .tk-tablo {
      width: 100%;
      border-collapse: collapse;
      font-size: 13px;
    }
    .tk-tablo th {
      font-size: 12px;
      white-space: nowrap;
      text-align: left;
      color: var(--muted);
      padding: 7px 8px;
      border-bottom: 1px solid var(--border);
    }
    .tk-tablo td {
      padding: 7px 8px;
      border-bottom: 1px solid rgba(48, 54, 61, 0.55);
      color: var(--text);
    }
    .tk-tablo tr:last-child td {
      border-bottom: 0;
    }
    .tk-tablo td.s, .tk-tablo th.s {
      text-align: right;
      white-space: nowrap;
      font-variant-numeric: tabular-nums;
    }
    .tk-tablo td.pay {
      min-width: 90px;
    }
    .tk-tablo td.baslik {
      max-width: 380px;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .tk-nokta {
      display: inline-block;
      width: 9px;
      height: 9px;
      border-radius: 2px;
      margin-right: 6px;
      vertical-align: baseline;
    }
    .tk-grafik {
      display: flex;
      align-items: flex-end;
      gap: 3px;
      height: 170px;
      padding-top: 18px;
      border-bottom: 1px solid var(--border);
    }
    .tk-sutun {
      flex: 1;
      min-width: 6px;
      height: 100%;
      display: flex;
      flex-direction: column-reverse;
      position: relative;
      cursor: default;
    }
    .tk-sutun i {
      display: block;
      width: 100%;
    }
    .tk-sutun i:last-child {
      border-radius: 3px 3px 0 0;
    }
    .tk-sutun:hover {
      filter: brightness(1.18);
    }
    .tk-eksen {
      display: flex;
      gap: 3px;
      margin-top: 3px;
    }
    .tk-eksen span {
      flex: 1;
      min-width: 6px;
      text-align: center;
      font-size: 10px;
      color: var(--muted);
      overflow: hidden;
      white-space: nowrap;
    }
    .tk-lejant {
      display: flex;
      gap: 12px;
      flex-wrap: wrap;
      font-size: 12px;
      color: var(--muted);
      margin-top: 8px;
    }
    .tk-izgara {
      display: grid;
      grid-template-columns: minmax(0, 2fr) minmax(0, 1fr);
      gap: 16px;
      align-items: start;
    }
    @media (max-width: 900px) {
      .tk-izgara { grid-template-columns: 1fr; }
    }
    .hm-satir {
      display: flex;
      justify-content: space-between;
      gap: 10px;
      padding: 6px 0;
      border-bottom: 1px dashed var(--border);
      font-size: 13px;
    }
    .hm-satir:last-child {
      border-bottom: 0;
    }
    .hm-satir span:first-child {
      color: var(--muted);
    }
    .tk-not {
      font-size: 12px;
      color: var(--muted);
      line-height: 1.5;
      margin: 4px 0 10px;
    }
    .nf-list {
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .nf-card {
      background: var(--card, var(--panel));
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 12px 14px;
      transition: border-color .15s ease;
    }
    .nf-card.gelen { border-left: 3px solid var(--purple); }
    .nf-card.unread {
      border-color: rgba(56, 189, 248, 0.55);
      box-shadow: inset 3px 0 0 #38bdf8;
    }
    .nf-service {
      display: flex;
      align-items: center;
      gap: 6px;
      font-size: 14.5px;
      font-weight: 700;
      letter-spacing: 0.01em;
      color: var(--text);
      margin-bottom: 7px;
      padding-bottom: 6px;
      border-bottom: 1px solid var(--border);
    }
    .nf-service.cyan { color: var(--accent); }
    .nf-service.green { color: var(--green); }
    .nf-service.yellow { color: var(--yellow); }
    .nf-service.red { color: var(--red); }
    .nf-service.purple { color: var(--purple); }
    .nf-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 8px;
      margin-bottom: 8px;
    }
    .nf-meta {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      font-size: 12px;
    }
    .nf-time {
      color: var(--muted);
      font-variant-numeric: tabular-nums;
      font-size: 12px;
    }
    .nf-body {
      font-size: 13px;
      line-height: 1.55;
      white-space: pre-wrap;
      word-break: break-word;
      color: var(--text);
    }
    .nf-body a {
      color: #38bdf8;
      text-decoration: underline;
    }
    .nf-att {
      margin-top: 10px;
      padding-top: 8px;
      border-top: 1px dashed var(--border);
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }
    .nf-att-name {
      font-size: 12px;
      color: var(--muted);
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      word-break: break-all;
    }
    .nf-att-thumb {
      max-width: 140px;
      max-height: 90px;
      border-radius: 6px;
      border: 1px solid var(--border);
      cursor: pointer;
      object-fit: cover;
    }
    .kota-serit {
      display: flex;
      align-items: flex-start;
      gap: 20px;
      flex-wrap: nowrap;
      font-size: 12px;
      color: var(--muted);
      line-height: 1.3;
      padding: 4px 0 2px;
    }
    .kota-serit .ks-col {
      display: flex;
      flex-direction: column;
      align-items: flex-start;
      text-align: left;
      gap: 4px;
    }
    .kota-serit .ks-title {
      color: var(--text);
      font-weight: 600;
      font-size: 12px;
      white-space: nowrap;
    }
    .kota-serit .ks-row {
      display: flex;
      align-items: center;
      gap: 10px;
      white-space: nowrap;
    }
    .kota-serit .tk-pay {
      width: 120px;
      height: 8px;
      margin: 0;
      background: var(--border);
      flex-shrink: 0;
    }
    .kota-serit .ks-pct {
      color: var(--text);
      font-weight: 600;
      font-size: 12px;
      white-space: nowrap;
    }
    .kota-serit .ks-reset {
      font-size: 11px;
      color: var(--muted);
      white-space: nowrap;
    }
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div>
        <h1>⚡ JRC Web Konsolu <span class="badge cyan">127.0.0.1</span></h1>
        <div class="sub">Görevleri tarayıcıdan Jev Router &amp; Yönetici (Director) akışına gönderin</div>
      </div>
      <div style="display:flex;align-items:center;gap:10px;flex-wrap:nowrap;">
        <div class="nav-tabs" id="mainTabs">
          <button type="button" id="fastToggle" class="fast-toggle" title="Hızlı: Gemini 4 Neon (Low) · Yavaş: Orchestrator (Carbon) (jrc fast on|off)">🚀 Hızlı · Neon (Low)</button>
          <button type="button" class="nav-tab active" data-tab="console">⚡ Görev Konsolu</button>
          <button type="button" class="nav-tab" data-tab="cron">⏰ Cron</button>
          <button type="button" class="nav-tab" data-tab="tokens">🔥 Token Harcama</button>
          <button type="button" class="nav-tab" data-tab="notifs">🔔 Bildirimler <span id="tabNotifBadge" class="badge cyan" style="display:none;font-size:11px;padding:1px 6px;"></span></button>
        </div>
        <div id="kotaSerit" class="kota-serit"></div>
        <div id="statusBadge" class="badge">Hazır</div>
      </div>
    </header>

    <div id="consolePanel" class="grid">
      <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
          <strong style="font-size:14px;">Geçmiş Görevler</strong>
          <button type="button" id="refreshJobsBtn" class="chip">Yenile</button>
        </div>
        <div class="job-search-wrap">
          <input type="search" id="jobSearch" placeholder="Görev ara… (metin, emir106, claude, done)" autocomplete="off" spellcheck="false" />
          <button type="button" id="jobSearchClear" aria-label="Temizle">✕</button>
        </div>
        <div id="jobUserFilters" class="chips" style="margin-top:0;margin-bottom:10px;"></div>
        <div id="jobList" class="job-list">
          <div class="sub">Yükleniyor...</div>
        </div>
      </div>

      <div class="col-mid">
        <form id="runForm" class="card">
          <div>
            <label for="task"><span id="promptLiveDot" class="prompt-live-dot" title="Sistem aktif"></span>Görev / Prompt <span class="sub">(Ctrl+Enter ile gönder)</span></label>
            <textarea id="task" name="task" placeholder="Yapılacak işi yazın (örn. merhaba dünya dosyası oluştur)..." spellcheck="false" required></textarea>
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:6px;">
              <button type="button" id="attachBtn" class="secondary">📎 Dosya ekle</button>
              <input type="file" id="attachInput" multiple style="display:none;" />
              <span id="attachList" class="sub"></span>
            </div>
          </div>

          <div class="actions">
            <label class="check-label">
              <input type="checkbox" id="dryRun" name="dry_run" />
              Dry-run (yalnızca karar testi)
            </label>
            <div style="display:flex;align-items:center;gap:8px;">
              <button type="button" id="cancelBtn" class="secondary" style="display:none;">✖ Vazgeç</button>
              <button type="submit" id="submitBtn" class="primary">🚀 Gönder</button>
            </div>
          </div>
        </form>

        <div id="resultBox" class="card">
          <div class="res-header">
            <strong style="font-size:14px;">İşlem Sonucu</strong>
            <span id="resultStatusBadge" class="badge" style="display:none;"></span>
          </div>
          <div id="resultContent">
            <div class="sub">Henüz sonuç yok.</div>
          </div>
        </div>
      </div>

      <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:10px;">
          <strong style="font-size:14px;">Karar &amp; Canlı Çıktı</strong>
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <span id="jobTimer" class="sub"></span>
            <button type="button" id="stopRunningBtn" class="btn-danger-sm" style="display:none;">⛔ İşlemi DURDUR</button>
            <button type="button" id="cancelQueuedBtn" class="btn-warn-sm" style="display:none;">⊘ İptal Et</button>
          </div>
        </div>

        <div id="decisionBox" class="decision-box">
          <div id="decisionGrid" class="decision-grid"></div>
        </div>

        <pre id="output">Henüz görev başlatılmadı.</pre>
      </div>
    </div>

    <section id="cronPanel" style="display:none;">
      <div class="card" style="margin-bottom:14px;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;padding:12px 16px;">
        <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap;">
          <strong style="font-size:15px;">⏰ Cron &amp; Zamanlayıcı Takvimi</strong>
          <div class="cron-subtabs" id="cronSubTabs">
            <button type="button" class="cron-subtab active" data-crontab="24h">📅 24 Saatlik Liste</button>
            <button type="button" class="cron-subtab" data-crontab="1m">⏱️ Her dk (1 Saatlik)</button>
            <button type="button" class="cron-subtab" data-crontab="5m">⏱️ Her 5 dk (1 Saatlik)</button>
            <button type="button" class="cron-subtab" data-crontab="10m">⏱️ Her 10 dk (1 Saatlik)</button>
          </div>
        </div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <span class="badge cyan" id="cronSummaryBadge">Yükleniyor...</span>
          <button type="button" id="cronYenile" class="secondary">↻ Yenile</button>
        </div>
      </div>
      <div id="cronContent">
        <div class="card sub">Cron takvimi yükleniyor...</div>
      </div>
    </section>

    <section id="tokenPanel" style="display:none;">
      <div class="card" style="margin-bottom:14px;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;padding:12px 16px;">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
          <strong style="font-size:15px;">🔥 Token Harcama &amp; Maliyet Defteri</strong>
          <div class="tk-donem" id="tkDonem">
            <button type="button" data-d="5s">Son 5 saat</button>
            <button type="button" data-d="bugun" class="aktif">Bugün</button>
            <button type="button" data-d="7g">7 gün</button>
            <button type="button" data-d="30g">30 gün</button>
            <button type="button" data-d="tum">Tümü</button>
          </div>
        </div>
        <div style="display:flex;align-items:center;gap:8px;">
          <span class="badge" id="tkYas"></span>
          <button type="button" id="tkYenile" class="chip" style="padding:5px 10px;font-size:12px;">↻ Yenile</button>
        </div>
      </div>

      <div class="tk-kpi" id="tkKpi"></div>
      <div class="tk-motorlar" id="tkMotorlar"></div>

      <div class="card">
        <div class="tk-card-head">
          <h3>Model bazında yakım</h3>
          <span class="badge cyan" id="tkModelRozet"></span>
        </div>
        <div class="tk-kaydir" id="tkModeller"></div>
      </div>

      <div class="card">
        <div class="tk-card-head">
          <h3>Günlük yakım · son 30 gün</h3>
          <div class="tk-olcu" id="tkOlcu">
            <button type="button" data-o="toplam" class="aktif">Toplam token</button>
            <button type="button" data-o="cikti">Çıktı token</button>
            <button type="button" data-o="usd">API eşdeğeri $</button>
          </div>
        </div>
        <div id="tkGrafik"></div>
      </div>

      <div class="tk-izgara">
        <div>
          <div class="card">
            <div class="tk-card-head">
              <h3>Son oturumlar (Claude)</h3>
              <span class="badge" id="tkOturumRozet"></span>
            </div>
            <div class="tk-kaydir" id="tkOturumlar"></div>
          </div>
        </div>
        <div>
          <div class="card">
            <div class="tk-card-head">
              <h3>Kaynak / proje</h3>
            </div>
            <div class="tk-kaydir" id="tkKaynaklar"></div>
          </div>
          <div class="card">
            <div class="tk-card-head">
              <h3>Antigravity (agy) kotası</h3>
            </div>
            <div id="tkKota"></div>
          </div>
          <div class="card">
            <div class="tk-card-head">
              <h3>Claude kotası (/usage)</h3>
            </div>
            <div id="tkClaudeKota"></div>
          </div>
        </div>
      </div>

      <p class="tk-not" id="tkNot"></p>
    </section>

    <section id="notifPanel" style="display:none;">
      <div class="card" style="margin-bottom:14px;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;padding:12px 16px;">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
          <strong style="font-size:15px;">🔔 Telegram Bildirimleri</strong>
          <div class="tk-donem" id="nfBotFilter">
            <button type="button" data-bot="" class="aktif">Tümü</button>
          </div>
          <select id="nfScope" style="width:auto;padding:4px 8px;font-size:12px;">
            <option value="mine">Bana gelenler + yazdıklarım</option>
            <option value="all">Tüm alıcılar / yazanlar</option>
          </select>
        </div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <span class="badge" id="nfSayiRozet">0 kayıt</span>
          <button type="button" id="nfOkunduBtn" class="chip" style="padding:5px 10px;font-size:12px;">✓ Okundu say</button>
          <button type="button" id="nfYenile" class="chip" style="padding:5px 10px;font-size:12px;">↻ Yenile</button>
        </div>
      </div>
      <div id="nfList" class="nf-list">
        <div class="card sub">Yükleniyor...</div>
      </div>
    </section>
  </div>

  <script>
    const JRC_TOKEN = __JRC_TOKEN_JSON__;
    const JRC_UI_VER = 22;

    const taskEl = document.getElementById('task');
    const attachBtn = document.getElementById('attachBtn');
    const attachInput = document.getElementById('attachInput');
    const attachListEl = document.getElementById('attachList');
    let attachedFiles = [];
    function renderAttachList() {
      attachListEl.innerHTML = '';
      attachedFiles.forEach((f, i) => {
        const chip = document.createElement('span');
        chip.className = 'chip';
        chip.textContent = '📎 ' + (f.name || f.saved_name) + ' ✕';
        chip.style.cursor = 'pointer';
        chip.title = 'Kaldır';
        chip.addEventListener('click', () => { attachedFiles.splice(i, 1); renderAttachList(); });
        attachListEl.appendChild(chip);
      });
    }
    function readFileB64(file) {
      return new Promise((resolve, reject) => {
        const r = new FileReader();
        r.onload = () => resolve(String(r.result).split(',')[1] || '');
        r.onerror = () => reject(r.error);
        r.readAsDataURL(file);
      });
    }
    async function uploadFiles(files) {
      for (const file of files) {
        attachListEl.textContent = '⏳ Yükleniyor: ' + file.name;
        try {
          const b64 = await readFileB64(file);
          const res = await fetch('/api/upload', {
            method: 'POST',
            headers: {'Content-Type': 'application/json', 'X-JRC-Token': JRC_TOKEN},
            body: JSON.stringify({name: file.name, data: b64})
          });
          const d = await res.json();
          if (!res.ok || !d.ok) throw new Error(d.error || res.statusText);
          attachedFiles.push(d.file);
        } catch (err) {
          alert('Dosya yüklenemedi (' + file.name + '): ' + err);
        }
      }
      renderAttachList();
    }
    attachBtn.addEventListener('click', () => attachInput.click());
    attachInput.addEventListener('change', async () => {
      const fl = Array.from(attachInput.files || []);
      attachInput.value = '';
      if (fl.length) await uploadFiles(fl);
    });
    taskEl.addEventListener('paste', async (ev) => {
      const items = Array.from((ev.clipboardData && ev.clipboardData.files) || []);
      if (items.length) { ev.preventDefault(); await uploadFiles(items); }
    });
    const toolEl = document.getElementById('tool');
    const dryRunEl = document.getElementById('dryRun');
    const submitBtn = document.getElementById('submitBtn');
    const cancelBtn = document.getElementById('cancelBtn');
    const outputEl = document.getElementById('output');
    const decisionBox = document.getElementById('decisionBox');
    const decisionGrid = document.getElementById('decisionGrid');
    const statusBadge = document.getElementById('statusBadge');
    const jobTimer = document.getElementById('jobTimer');
    const stopRunningBtn = document.getElementById('stopRunningBtn');
    const cancelQueuedBtn = document.getElementById('cancelQueuedBtn');
    const jobListEl = document.getElementById('jobList');
    const jobSearchEl = document.getElementById('jobSearch');
    const jobSearchClearEl = document.getElementById('jobSearchClear');
    const jobUserFiltersEl = document.getElementById('jobUserFilters');
    const resultStatusBadge = document.getElementById('resultStatusBadge');
    const resultContent = document.getElementById('resultContent');

    let activeJobId = null;
    let pollTimer = null;
    let startTimeMs = null;
    let allJobs = [];
    let selectedJobUser = '__ALL__';
    try {
      const savedUser = localStorage.getItem('jrcJobUser');
      if (savedUser) selectedJobUser = savedUser;
    } catch (e) {}

    function updateCancelVisibility() {
      cancelBtn.style.display = taskEl.value.trim() ? 'inline-flex' : 'none';
    }

    taskEl.addEventListener('input', updateCancelVisibility);

    cancelBtn.addEventListener('click', () => {
      taskEl.value = '';
      updateCancelVisibility();
      taskEl.focus();
    });

    updateCancelVisibility();

    taskEl.addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
        e.preventDefault();
        document.getElementById('runForm').requestSubmit();
      }
    });

    function renderDecision(dec, dryRun) {
      if (!dec) {
        decisionBox.style.display = 'none';
        return;
      }
      decisionBox.style.display = 'block';
      const toolClass = dec.tool === 'claude' ? 'green' : 'cyan';
      const m = dec.metrics || {};
      decisionGrid.innerHTML = '';

      const items = [
        { text: `Araç: ${dec.tool}`, cls: toolClass },
        { text: `Model: ${dec.model}`, cls: 'purple' },
        { text: `Efor: ${dec.effort}`, cls: 'yellow' },
      ];
      if (dec.label) {
        items.push({ text: dec.label, cls: '' });
      }
      if (m.complexity_level) {
        items.push({ text: `Karmaşıklık: ${m.complexity_level} (${m.complexity_score})`, cls: '' });
      }
      if (dryRun) {
        items.push({ text: 'DRY-RUN', cls: 'yellow' });
      }

      for (const it of items) {
        const span = document.createElement('span');
        span.className = 'badge ' + (it.cls || '');
        span.textContent = it.text;
        decisionGrid.appendChild(span);
      }
    }

    function updateJobActionButtons(status) {
      if (stopRunningBtn) {
        stopRunningBtn.style.display = (activeJobId && status === 'running') ? 'inline-flex' : 'none';
        stopRunningBtn.disabled = false;
        stopRunningBtn.textContent = '⛔ İşlemi DURDUR';
      }
      if (cancelQueuedBtn) {
        cancelQueuedBtn.style.display = (activeJobId && status === 'queued') ? 'inline-flex' : 'none';
        cancelQueuedBtn.disabled = false;
        cancelQueuedBtn.textContent = '⊘ İptal Et';
      }
    }

    function setStatus(status, exitCode, queuePos, stoppedByUser) {
      const promptLiveDot = document.getElementById('promptLiveDot');
      if (promptLiveDot) {
        if (status === 'error') {
          promptLiveDot.classList.add('error');
          promptLiveDot.title = `Hata (kod: ${exitCode ?? 1})`;
        } else {
          promptLiveDot.classList.remove('error');
          promptLiveDot.title = 'Sistem aktif';
        }
      }
      if (status === 'queued') {
        statusBadge.className = 'badge purple';
        statusBadge.textContent = queuePos ? `🕒 Sırada (#${queuePos})` : '🕒 Sırada';
      } else if (status === 'cancelled') {
        statusBadge.className = stoppedByUser ? 'badge red' : 'badge';
        statusBadge.textContent = stoppedByUser ? '⛔ Durduruldu' : '⊘ Sıradan çıkarıldı';
      } else if (status === 'running') {
        statusBadge.className = 'badge yellow';
        statusBadge.textContent = '⏳ Çalışıyor...';
      } else if (status === 'done') {
        statusBadge.className = 'badge green';
        statusBadge.textContent = '✓ Tamamlandı';
      } else if (status === 'error') {
        statusBadge.className = 'badge red';
        statusBadge.textContent = `✗ Hata (kod: ${exitCode ?? 1})`;
      } else {
        statusBadge.className = 'badge';
        statusBadge.textContent = 'Hazır';
      }
    }

    function extractResultText(data) {
      if (typeof data.result_output === 'string' && data.result_output.trim() !== '') {
        return data.result_output.trim();
      }
      if (data.status === 'queued') {
        return `🕒 Sırada bekliyor (#${data.queue_pos || '?'}). Önceki görev bitince otomatik başlayacak.`;
      }
      const raw = (data.output || '').trim();
      if (data.status === 'cancelled' && !raw) {
        return data.stopped_by_user
          ? '⛔ Kullanıcı tarafından durduruldu.'
          : '⊘ Sıradan çıkarıldı (iptal).';
      }
      if (data.status === 'running') {
        if (raw.startsWith('⏳')) {
          return raw;
        }
        if (raw.includes('iş emri hazırlanıyor') || raw.includes('iş emri (')) {
          return '⏳ İş emri hazırlandı, yürütücü ajan çalışıyor...';
        }
        if (!raw) {
          return '⏳ Çıktı bekleniyor...';
        }
        return '⏳ Yürütücü ajan çalışıyor...';
      }
      if (!raw) {
        return '(Çıktı yok)';
      }
      if (data.dry_run || data.status === 'error' || data.status === 'cancelled') {
        return raw;
      }
      const cmdMatch = raw.match(/^\\s*└─ Komut\\s*:[^\\n]*\\n+/m);
      const baseText = cmdMatch ? raw.slice(cmdMatch.index + cmdMatch[0].length).trim() : raw;
      const cleanLines = baseText
        .split('\\n')
        .map((ln) => ln.trim())
        .filter((ln) => ln && !ln.startsWith('🎬 Yönetici') && !ln.startsWith('✓ Ajan oturumu tamamlandı.') && !ln.startsWith('🧠 Hafıza Notu') && !/^\\[\\s*KATEGOR(?:İ|I|ILER|İLER)\\s*:/i.test(ln) && !/^(?:🔧|▶|💬)\\s/.test(ln));
      return cleanLines.length ? cleanLines.slice(-24).join('\\n') : '(Özet yok)';
    }

    function classifyResultLine(line, jobStatus) {
      const t = line.trim();
      if (!t) return 'res-empty';
      if (
        t.includes('✗') ||
        t.includes('⛔') ||
        /^(traceback\\b|error:|hata:|exception\\b)/i.test(t) ||
        /\\b(traceback|syntaxerror|typeerror|valueerror|runtimeerror)\\b/i.test(t)
      ) {
        return 'res-red';
      }
      if (t.includes('✓') || t.includes('✅')) {
        return 'res-green';
      }
      if (t.includes('⚠') || t.includes('⊘') || /(^|\\s)(uyarı|warning)(\\s|:|,|\\.|$)/i.test(t)) {
        return 'res-yellow';
      }
      if (t.includes('├─') || t.includes('└─') || t.startsWith('│') || t.startsWith('🎬')) {
        return 'res-muted';
      }
      if (/^#{1,4}\\s+/.test(t) || t.startsWith('⚡') || t.startsWith('▸') || t.startsWith('📌')) {
        return 'res-heading';
      }
      if (/(0\\s+(js\\s+)?hata|hatasız|hata\\s+(yok|bulunmadı|oluşmadı|çıkmadı|giderildi|düzeltildi|çözüldü|temizlendi|kaldırıldı|alınmadı)|hatalar\\s+(giderildi|düzeltildi|çözüldü)|no\\s+error|0\\s+error|error\\s+(fixed|resolved|cleared))/i.test(t)) {
        return 'res-green';
      }
      if (
        jobStatus === 'done' &&
        /(^|\\s)(başarılı|başarıyla|başarı|tamamlandı|düzeltildi|giderildi|çözüldü|güncellendi|oluşturuldu|eklendi|yapıldı|kaydedildi|uygulandı|doğrulandı|çalışıyor|hazır|aktif)(\\s|:|,|\\.|!|$)/i.test(t)
      ) {
        return 'res-green';
      }
      if (
        jobStatus !== 'done' &&
        /(^|\\s)(hata|error|başarısız)(\\s|:|,|\\.|$)/i.test(t)
      ) {
        return 'res-red';
      }
      if (/(^|\\s)(başarılı|başarıyla|başarı|tamamlandı)(\\s|:|,|\\.|!|$)/i.test(t)) {
        return 'res-green';
      }
      return '';
    }

    function appendLinkified(el, text) {
      const re = /https?:\\/\\/[^\\s<>"'`)\\]]+/g;
      let last = 0, m;
      while ((m = re.exec(text)) !== null) {
        let url = m[0].replace(/[.,;:!?*]+$/, '');
        if (m.index > last) el.appendChild(document.createTextNode(text.slice(last, m.index)));
        const a = document.createElement('a');
        a.href = url;
        a.textContent = url;
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
        el.appendChild(a);
        last = m.index + url.length;
        re.lastIndex = last;
      }
      if (last < text.length) el.appendChild(document.createTextNode(text.slice(last)));
    }

    function extractTaskAttachments(data) {
      const out = [];
      const seen = new Set();
      if (data && Array.isArray(data.attachments) && data.attachments.length) {
        for (const a of data.attachments) {
          if (!a || !a.path) continue;
          const p = String(a.path).trim();
          if (!p || seen.has(p)) continue;
          seen.add(p);
          const name = String(a.name || p.split('/').pop() || p);
          const isImg = Boolean(a.is_image) || /\\.(png|jpe?g|webp|gif|heic|heif)$/i.test(p);
          out.push({ name, path: p, is_image: isImg });
        }
        return out;
      }
      const taskStr = (data && typeof data.task === 'string') ? data.task : '';
      const markerIdx = taskStr.indexOf('[Ekli Dosyalar]:');
      if (markerIdx !== -1) {
        const tail = taskStr.slice(markerIdx + '[Ekli Dosyalar]:'.length);
        const lines = tail.split(/\\r?\\n/);
        for (const ln of lines) {
          const m = ln.match(/^\\s*-\\s+([^:]+):\\s+(\\/\\S+?)(?:\\s+\\([^)]*\\))?\\s*$/);
          if (!m) continue;
          const name = m[1].trim();
          const p = m[2].trim();
          if (!p || seen.has(p)) continue;
          seen.add(p);
          const isImg = /\\.(png|jpe?g|webp|gif|heic|heif)$/i.test(p);
          out.push({ name: name || p.split('/').pop() || p, path: p, is_image: isImg });
        }
      }
      return out;
    }

    let lastRenderedResultKey = null;

    function renderResult(data) {
      if (!data) {
        lastRenderedResultKey = null;
        resultStatusBadge.style.display = 'none';
        const empty = document.createElement('div');
        empty.className = 'sub';
        empty.textContent = 'Henüz sonuç yok.';
        resultContent.replaceChildren(empty);
        return;
      }

      const resultText = extractResultText(data);
      const mediaSource = (typeof data.result_full === 'string' && data.result_full.trim() !== '')
        ? data.result_full
        : resultText;
      const taskAttachments = extractTaskAttachments(data);
      const attKey = taskAttachments.map(a => a.path).join(',');
      const renderKey = [
        data.id || '',
        data.no || '',
        data.status || '',
        data.exit_code ?? '',
        data.queue_pos ?? '',
        data.stopped_by_user ? '1' : '0',
        data.created_at || '',
        data.started_at || '',
        data.finished_at || '',
        attKey,
        resultText,
        mediaSource
      ].join('|');
      if (renderKey === lastRenderedResultKey && resultContent.childElementCount > 0) {
        return;
      }
      lastRenderedResultKey = renderKey;

      resultStatusBadge.style.display = 'inline-flex';
      if (data.status === 'done') {
        resultStatusBadge.className = 'badge green';
        resultStatusBadge.textContent = '✓ Tamamlandı';
      } else if (data.status === 'error') {
        resultStatusBadge.className = 'badge red';
        resultStatusBadge.textContent = `✗ Hata (kod: ${data.exit_code ?? 1})`;
      } else if (data.status === 'running') {
        resultStatusBadge.className = 'badge yellow';
        resultStatusBadge.textContent = '⏳ Çalışıyor';
      } else if (data.status === 'queued') {
        resultStatusBadge.className = 'badge purple';
        resultStatusBadge.textContent = data.queue_pos ? `🕒 Sırada (#${data.queue_pos})` : '🕒 Sırada';
      } else if (data.status === 'cancelled') {
        resultStatusBadge.className = data.stopped_by_user ? 'badge red' : 'badge';
        resultStatusBadge.textContent = data.stopped_by_user ? '⛔ Durduruldu' : '⊘ Sıradan çıkarıldı';
      } else {
        resultStatusBadge.className = 'badge';
        resultStatusBadge.textContent = data.status || 'Hazır';
      }

      const frag = document.createDocumentFragment();

      const taskDiv = document.createElement('div');
      taskDiv.className = 'res-task';
      if (data.no) {
        const emirSpan = document.createElement('span');
        emirSpan.className = 'emir-tag';
        emirSpan.textContent = `emir${data.no}`;
        taskDiv.appendChild(emirSpan);
      }
      taskDiv.appendChild(document.createTextNode((data.dry_run ? '[DRY-RUN] ' : '') + (data.task || '—')));
      frag.appendChild(taskDiv);

      if (taskAttachments.length) {
        const attDiv = document.createElement('div');
        attDiv.className = 'res-attachments';
        for (const a of taskAttachments) {
          const chip = document.createElement('span');
          chip.className = 'res-att-chip';
          const fileUrl = '/api/file?path=' + encodeURIComponent(a.path);

          const link = document.createElement('a');
          link.className = 'res-att-link';
          link.href = fileUrl;
          link.target = '_blank';
          link.rel = 'noopener noreferrer';
          link.title = a.path;

          if (a.is_image) {
            const thumb = document.createElement('img');
            thumb.className = 'res-att-thumb';
            thumb.src = '/api/image?path=' + encodeURIComponent(a.path);
            thumb.alt = a.name;
            thumb.loading = 'lazy';
            thumb.addEventListener('error', () => { thumb.remove(); });
            link.appendChild(thumb);
          }

          link.appendChild(document.createTextNode('📎 ' + a.name));
          chip.appendChild(link);

          const dl = document.createElement('a');
          dl.className = 'res-att-dl';
          dl.href = fileUrl + '&download=1';
          dl.title = 'İndir: ' + a.name;
          dl.textContent = '⬇';
          chip.appendChild(dl);

          attDiv.appendChild(chip);
        }
        frag.appendChild(attDiv);
      }

      const metaDiv = document.createElement('div');
      metaDiv.className = 'res-meta';
      const dec = data.decision;
      const modelTag = dec ? `${dec.tool}:${dec.model}` : (data.tool || 'auto');
      const modelCls = dec ? (dec.tool === 'claude' ? 'green' : 'cyan') : '';
      const exitDefined = data.exit_code !== null && data.exit_code !== undefined;
      const exitCls = exitDefined ? (data.exit_code === 0 ? 'green' : 'red') : '';
      const metaBadges = [
        { text: modelTag, cls: modelCls },
        { text: exitDefined ? `Çıkış: ${data.exit_code}` : 'Çıkış: —', cls: exitCls },
      ];
      if (data.created_at) {
        metaBadges.push({ text: `Oluşturma: ${data.created_at}`, cls: '' });
      }
      if (data.started_at) {
        metaBadges.push({ text: `Başlama: ${data.started_at}`, cls: '' });
      }
      if (data.finished_at) {
        metaBadges.push({ text: `Bitiş: ${data.finished_at}`, cls: '' });
      }
      for (const b of metaBadges) {
        const sp = document.createElement('span');
        sp.className = 'badge' + (b.cls ? ' ' + b.cls : '');
        sp.textContent = b.text;
        metaDiv.appendChild(sp);
      }
      frag.appendChild(metaDiv);

      const bodyDiv = document.createElement('div');
      bodyDiv.className = 'res-body';
      const lines = resultText.split('\\n');
      for (const line of lines) {
        const lineEl = document.createElement('div');
        const cls = classifyResultLine(line, data.status);
        lineEl.className = 'res-line' + (cls ? ' ' + cls : '');
        if (cls !== 'res-empty') {
          appendLinkified(lineEl, line);
        }
        bodyDiv.appendChild(lineEl);
      }
      frag.appendChild(bodyDiv);

      const imgPaths = extractImagePaths(mediaSource);
      if (imgPaths.length) {
        const galleryDiv = document.createElement('div');
        galleryDiv.className = 'res-gallery';
        for (const imgPath of imgPaths) {
          const cardBtn = document.createElement('button');
          cardBtn.type = 'button';
          cardBtn.className = 'res-thumb-card';
          cardBtn.title = imgPath + ' (Büyütmek için tıklayın)';

          const imgUrl = '/api/image?path=' + encodeURIComponent(imgPath);
          const fileName = imgPath.split('/').pop() || imgPath;

          const imgEl = document.createElement('img');
          imgEl.className = 'res-thumb-img';
          imgEl.src = imgUrl;
          imgEl.alt = fileName;
          imgEl.loading = 'lazy';
          imgEl.addEventListener('error', () => {
            cardBtn.remove();
            if (!galleryDiv.childElementCount) {
              galleryDiv.remove();
            }
          });

          const capEl = document.createElement('span');
          capEl.className = 'res-thumb-cap';
          capEl.textContent = '🔍 ' + fileName;

          cardBtn.appendChild(imgEl);
          cardBtn.appendChild(capEl);
          cardBtn.addEventListener('click', () => openImageLightbox(imgUrl, imgPath));
          galleryDiv.appendChild(cardBtn);
        }
        frag.appendChild(galleryDiv);
      }

      const videoPaths = extractVideoPaths(mediaSource);
      if (videoPaths.length) {
        const videosDiv = document.createElement('div');
        videosDiv.className = 'res-videos';
        for (const videoPath of videoPaths) {
          const cardDiv = document.createElement('div');
          cardDiv.className = 'res-video-card';
          cardDiv.title = videoPath;

          const headDiv = document.createElement('div');
          headDiv.className = 'res-video-head';

          const fileName = videoPath.split('/').pop() || videoPath;
          const nameSpan = document.createElement('span');
          nameSpan.className = 'res-file-name';
          nameSpan.title = videoPath;
          nameSpan.textContent = '🎬 ' + fileName;

          const actionsDiv = document.createElement('div');
          actionsDiv.className = 'res-file-actions';

          const encodedPath = encodeURIComponent(videoPath);
          const videoUrl = '/api/file?path=' + encodedPath;

          const openLink = document.createElement('a');
          openLink.className = 'res-file-btn primary';
          openLink.target = '_blank';
          openLink.rel = 'noopener';
          openLink.href = videoUrl;
          openLink.textContent = 'Yeni Sekmede Aç';

          const dlLink = document.createElement('a');
          dlLink.className = 'res-file-btn';
          dlLink.href = videoUrl + '&download=1';
          dlLink.setAttribute('download', fileName);
          dlLink.textContent = 'İndir';

          actionsDiv.appendChild(openLink);
          actionsDiv.appendChild(dlLink);
          headDiv.appendChild(nameSpan);
          headDiv.appendChild(actionsDiv);

          const videoEl = document.createElement('video');
          videoEl.className = 'res-video-player';
          videoEl.controls = true;
          videoEl.preload = 'metadata';
          videoEl.playsInline = true;
          videoEl.src = videoUrl;
          videoEl.addEventListener('error', () => {
            cardDiv.remove();
            if (!videosDiv.childElementCount) {
              videosDiv.remove();
            }
          });

          cardDiv.appendChild(headDiv);
          cardDiv.appendChild(videoEl);
          videosDiv.appendChild(cardDiv);
        }
        frag.appendChild(videosDiv);
      }

      const audioPaths = extractAudioPaths(mediaSource);
      if (audioPaths.length) {
        const audiosDiv = document.createElement('div');
        audiosDiv.className = 'res-audios';
        for (const audioPath of audioPaths) {
          const cardDiv = document.createElement('div');
          cardDiv.className = 'res-audio-card';
          cardDiv.title = audioPath;

          const headDiv = document.createElement('div');
          headDiv.className = 'res-audio-head';

          const fileName = audioPath.split('/').pop() || audioPath;
          const nameSpan = document.createElement('span');
          nameSpan.className = 'res-file-name';
          nameSpan.title = audioPath;
          nameSpan.textContent = '🎵 ' + fileName;

          const actionsDiv = document.createElement('div');
          actionsDiv.className = 'res-file-actions';

          const encodedPath = encodeURIComponent(audioPath);
          const audioUrl = '/api/file?path=' + encodedPath;

          const openLink = document.createElement('a');
          openLink.className = 'res-file-btn primary';
          openLink.target = '_blank';
          openLink.rel = 'noopener';
          openLink.href = audioUrl;
          openLink.textContent = 'Aç';

          const dlLink = document.createElement('a');
          dlLink.className = 'res-file-btn';
          dlLink.href = audioUrl + '&download=1';
          dlLink.setAttribute('download', fileName);
          dlLink.textContent = 'İndir';

          actionsDiv.appendChild(openLink);
          actionsDiv.appendChild(dlLink);
          headDiv.appendChild(nameSpan);
          headDiv.appendChild(actionsDiv);

          const audioEl = document.createElement('audio');
          audioEl.className = 'res-audio-player';
          audioEl.controls = true;
          audioEl.preload = 'metadata';
          audioEl.src = audioUrl;

          cardDiv.appendChild(headDiv);
          cardDiv.appendChild(audioEl);
          audiosDiv.appendChild(cardDiv);
        }
        frag.appendChild(audiosDiv);
      }

      const filePaths = extractFilePaths(mediaSource);
      if (filePaths.length) {
        const filesDiv = document.createElement('div');
        filesDiv.className = 'res-files';
        for (const filePath of filePaths) {
          const rowDiv = document.createElement('div');
          rowDiv.className = 'res-file-row';
          rowDiv.title = filePath;

          const fileName = filePath.split('/').pop() || filePath;
          const nameSpan = document.createElement('span');
          nameSpan.className = 'res-file-name';
          nameSpan.title = filePath;
          nameSpan.textContent = getFileIcon(fileName) + ' ' + fileName;

          const actionsDiv = document.createElement('div');
          actionsDiv.className = 'res-file-actions';

          const encodedPath = encodeURIComponent(filePath);
          const openLink = document.createElement('a');
          openLink.className = 'res-file-btn primary';
          openLink.target = '_blank';
          openLink.rel = 'noopener';
          openLink.href = '/api/file?path=' + encodedPath;
          openLink.textContent = 'Aç';

          const dlLink = document.createElement('a');
          dlLink.className = 'res-file-btn';
          dlLink.href = '/api/file?path=' + encodedPath + '&download=1';
          dlLink.setAttribute('download', fileName);
          dlLink.textContent = 'İndir';

          actionsDiv.appendChild(openLink);
          actionsDiv.appendChild(dlLink);
          rowDiv.appendChild(nameSpan);
          rowDiv.appendChild(actionsDiv);
          filesDiv.appendChild(rowDiv);
        }
        frag.appendChild(filesDiv);
      }

      resultContent.replaceChildren(frag);
    }

    function normalizeMediaCandidate(raw) {
      let p = (raw || '').trim();
      try { p = decodeURIComponent(p); } catch (e) {}
      if (p.startsWith('~/Desktop/')) {
        p = '/home/efe/Desktop/' + p.slice('~/Desktop/'.length);
      } else if (p.startsWith('artifacts/') || p.startsWith('projeler/')) {
        p = '/home/efe/Desktop/jev/' + p;
      }
      return p;
    }

    function extractImagePaths(text) {
      if (!text) return [];
      const re = /(?:^|[\\s"'`([<=]|file:\\/\\/)((?:\\/[A-Za-z0-9_]|~\\/Desktop\\/|artifacts\\/|projeler\\/)[^\\s"'`<>()\\[\\]*?]*\\.(?:png|jpe?g|webp|gif))/gi;
      const seen = new Set();
      const paths = [];
      let m;
      while ((m = re.exec(text)) !== null) {
        const p = normalizeMediaCandidate(m[1]);
        if (p && !seen.has(p)) {
          seen.add(p);
          paths.push(p);
        }
      }
      return paths;
    }

    function extractVideoPaths(text) {
      if (!text) return [];
      const re = /(?:^|[\\s"'`([<=]|file:\\/\\/)((?:\\/[A-Za-z0-9_]|~\\/Desktop\\/|artifacts\\/|projeler\\/)[^\\s"'`<>\\[\\]*?\\r\\n]*\\.(?:mp4|webm|mov|mkv|m4v))(?=$|[\\s"'`)\\]>.,;!?])/gi;
      const seen = new Set();
      const paths = [];
      let m;
      while ((m = re.exec(text)) !== null) {
        const p = normalizeMediaCandidate(m[1]);
        if (p && !seen.has(p)) {
          seen.add(p);
          paths.push(p);
        }
      }
      const reQuoted = /["'`](\\/[A-Za-z0-9_][^"'`<>\\[\\]*?\\r\\n]*?\\.(?:mp4|webm|mov|mkv|m4v)|(?:~\\/Desktop\\/|artifacts\\/|projeler\\/)[^"'`<>\\[\\]*?\\r\\n]*?\\.(?:mp4|webm|mov|mkv|m4v))["'`]/gi;
      while ((m = reQuoted.exec(text)) !== null) {
        const p = normalizeMediaCandidate(m[1]);
        if (p && !seen.has(p)) {
          seen.add(p);
          paths.push(p);
        }
      }
      return paths;
    }

    function getFileIcon(fileName) {
      const ext = (fileName.split('.').pop() || '').toLowerCase();
      if (ext === 'pdf') return '📄';
      if (['xlsx', 'xls', 'csv', 'tsv', 'ods'].includes(ext)) return '📊';
      if (['zip', 'tar', 'gz', 'tgz', '7z', 'rar', 'bz2', 'xz', 'apk', 'deb'].includes(ext)) return '📦';
      if (['doc', 'docx', 'odt', 'rtf', 'txt', 'md', 'srt', 'vtt'].includes(ext)) return '📝';
      if (['blend', 'glb', 'gltf', 'obj', 'fbx', 'stl', 'svg', 'psd', 'ai', 'eps'].includes(ext)) return '🎨';
      return '📎';
    }

    function extractAudioPaths(text) {
      if (!text) return [];
      const re = /(?:^|[\\s"'`([<=]|file:\\/\\/)((?:\\/[A-Za-z0-9_]|~\\/Desktop\\/|artifacts\\/|projeler\\/)[^\\s"'`<>()\\[\\]*?]*\\.(?:mp3|wav|ogg|oga|m4a|aac|flac|opus))(?=$|[\\s"'`)\\]>.,;!?])/gi;
      const seen = new Set();
      const paths = [];
      let m;
      while ((m = re.exec(text)) !== null) {
        const p = normalizeMediaCandidate(m[1]);
        if (p && !seen.has(p)) {
          seen.add(p);
          paths.push(p);
        }
      }
      return paths;
    }

    function extractFilePaths(text) {
      if (!text) return [];
      const mediaExts = new Set(['png','jpg','jpeg','webp','gif','heic','heif','mp4','webm','mov','mkv','m4v','mp3','wav','ogg','oga','m4a','aac','flac','opus']);
      const generalExts = new Set(['pdf','docx','doc','xlsx','xls','csv','tsv','pptx','ppt','odt','ods','rtf','txt','md','json','xml','yaml','yml','srt','vtt','html','htm','zip','tar','gz','tgz','7z','rar','bz2','xz','apk','deb','blend','glb','gltf','obj','fbx','stl','svg','psd','ai','eps']);
      const re = /(?:^|[\\s"'`([<=]|file:\\/\\/)((?:\\/[A-Za-z0-9_]|~\\/Desktop\\/|artifacts\\/|projeler\\/)[^\\s"'`<>()\\[\\]*?]*\\.[A-Za-z0-9]{1,10})(?=$|[\\s"'`)\\]>.,;!?])/gi;
      const seen = new Set();
      const paths = [];
      let m;
      while ((m = re.exec(text)) !== null) {
        const p = normalizeMediaCandidate(m[1]);
        if (!p || seen.has(p)) continue;
        const ext = (p.split('.').pop() || '').toLowerCase();
        if (mediaExts.has(ext)) continue;
        const inArtifacts = p.includes('/artifacts/');
        if (inArtifacts || generalExts.has(ext)) {
          seen.add(p);
          paths.push(p);
        }
      }
      return paths;
    }

    function extractPdfPaths(text) {
      return extractFilePaths(text).filter((p) => /\\.pdf$/i.test(p));
    }

    let activeLightboxEl = null;

    function closeImageLightbox() {
      if (activeLightboxEl) {
        activeLightboxEl.remove();
        activeLightboxEl = null;
      }
    }

    function openImageLightbox(imgUrl, filePath) {
      closeImageLightbox();
      const overlay = document.createElement('div');
      overlay.className = 'img-lightbox';
      overlay.setAttribute('role', 'dialog');
      overlay.setAttribute('aria-modal', 'true');

      const closeBtn = document.createElement('button');
      closeBtn.type = 'button';
      closeBtn.className = 'img-lightbox-close';
      closeBtn.textContent = '✕ Kapat (ESC)';
      closeBtn.addEventListener('click', (ev) => {
        ev.stopPropagation();
        closeImageLightbox();
      });

      const fullImg = document.createElement('img');
      fullImg.className = 'img-lightbox-img';
      fullImg.src = imgUrl;
      fullImg.alt = filePath.split('/').pop() || filePath;
      fullImg.addEventListener('click', (ev) => ev.stopPropagation());

      const cap = document.createElement('div');
      cap.className = 'img-lightbox-cap';
      cap.textContent = filePath;
      cap.addEventListener('click', (ev) => ev.stopPropagation());

      overlay.appendChild(closeBtn);
      overlay.appendChild(fullImg);
      overlay.appendChild(cap);
      overlay.addEventListener('click', (ev) => {
        if (ev.target === overlay) {
          closeImageLightbox();
        }
      });

      document.body.appendChild(overlay);
      activeLightboxEl = overlay;
    }

    document.addEventListener('keydown', (ev) => {
      if (ev.key === 'Escape' && activeLightboxEl) {
        closeImageLightbox();
      }
    });

    async function pollJob(jobId) {
      if (pollTimer) clearTimeout(pollTimer);
      try {
        const res = await fetch(`/api/job/${encodeURIComponent(jobId)}`, {
          headers: { 'X-JRC-Token': JRC_TOKEN }
        });
        const data = await res.json();
        if (activeJobId && jobId !== activeJobId) return;
        if (!data.ok) {
          outputEl.textContent = 'Hata: ' + (data.error || 'İş okunamadı');
          updateJobActionButtons(null);
          submitBtn.disabled = false;
          return;
        }
        renderDecision(data.decision, data.dry_run);
        renderResult(data);
        if (data.ui_ver && data.ui_ver !== JRC_UI_VER) {
          location.reload();
          return;
        }
        if (data.status === 'queued') {
          outputEl.textContent = (data.output || '') + `🕒 Sırada bekliyor (#${data.queue_pos || '?'}). Önceki görev bitince otomatik başlayacak.`;
        } else {
          outputEl.textContent = data.output || '(Çıktı bekleniyor...)';
        }
        outputEl.scrollTop = outputEl.scrollHeight;
        setStatus(data.status, data.exit_code, data.queue_pos, data.stopped_by_user);
        updateJobActionButtons(data.status);

        if (startTimeMs && data.status === 'running') {
          const sec = ((Date.now() - startTimeMs) / 1000).toFixed(1);
          jobTimer.textContent = `${sec} sn`;
        } else if (data.finished_at) {
          jobTimer.textContent = data.finished_at;
        }

        if (data.status === 'running' || data.status === 'queued') {
          if (data.status === 'running' && lastPolledStatus === 'queued') startTimeMs = Date.now();
          pollTimer = setTimeout(() => pollJob(jobId), data.status === 'queued' ? 1500 : 650);
          if (data.status !== lastPolledStatus) loadJobs();
        } else {
          loadJobs();
        }
        lastPolledStatus = data.status;
      } catch (err) {
        submitBtn.disabled = false;
      }
    }

    let lastPolledStatus = null;

    async function cancelJob(jobId) {
      try {
        await fetch('/api/cancel', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-JRC-Token': JRC_TOKEN },
          body: JSON.stringify({ id: jobId })
        });
      } catch (e) {}
      loadJobs();
      if (jobId === activeJobId) pollJob(jobId);
    }

    async function stopJob(jobId) {
      if (!jobId) return;
      if (!confirm('Bu işlem durdurulsun mu?')) return;
      if (jobId === activeJobId) {
        if (stopRunningBtn) {
          stopRunningBtn.disabled = true;
          stopRunningBtn.textContent = '⏳ Durduruluyor...';
        }
        if (cancelQueuedBtn) {
          cancelQueuedBtn.disabled = true;
        }
      }
      try {
        await fetch('/api/stop', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-JRC-Token': JRC_TOKEN },
          body: JSON.stringify({ id: jobId })
        });
      } catch (e) {}
      await loadJobs();
      if (jobId === activeJobId) await pollJob(jobId);
    }

    if (stopRunningBtn) {
      stopRunningBtn.addEventListener('click', () => {
        if (activeJobId) stopJob(activeJobId);
      });
    }
    if (cancelQueuedBtn) {
      cancelQueuedBtn.addEventListener('click', () => {
        if (activeJobId) stopJob(activeJobId);
      });
    }

    function getJobUserName(j) {
      return (j && j.user_name ? String(j.user_name).trim() : '');
    }

    // kayserimimar.com/render SaaS işleri: otomasyonun etiketlediği işler + elle yazılmış kayserimimar/KM-XXXXXXXX emirleri
    function isKmJob(j) {
      if (!j) return false;
      if (j.etiket === 'kayserimimar') return true;
      return /kayserimimar|\bKM-[A-Z0-9]{8}\b/i.test(String(j.task || ''));
    }

    function isSelfJob(j) {
      return !getJobUserName(j) && (j.user_id === null || j.user_id === undefined);
    }

    function renderJobUserFilters() {
      if (!jobUserFiltersEl) return;
      const counts = new Map();
      let selfCount = 0;
      for (const j of allJobs) {
        if (isSelfJob(j)) {
          selfCount += 1;
        } else {
          const uname = getJobUserName(j) || (j.user_id ? ('UID ' + j.user_id) : '');
          if (uname) counts.set(uname, (counts.get(uname) || 0) + 1);
        }
      }

      const sortedUsers = Array.from(counts.entries()).sort((a, b) => {
        if (b[1] !== a[1]) return b[1] - a[1];
        return a[0].localeCompare(b[0], 'tr');
      });

      const validKeys = new Set(['__ALL__', '__ME__', '__KM__']);
      for (const [uname] of sortedUsers) validKeys.add(uname);
      if (!validKeys.has(selectedJobUser)) {
        selectedJobUser = '__ALL__';
        try { localStorage.setItem('jrcJobUser', selectedJobUser); } catch (e) {}
      }

      const kmCount = allJobs.filter(isKmJob).length;
      const items = [
        { key: '__ALL__', label: `Tümü (${allJobs.length})` },
        { key: '__ME__', label: `Ben (${selfCount})` },
        { key: '__KM__', label: `🏛️ kayserimimar (${kmCount})` },
      ];
      for (const [uname, cnt] of sortedUsers) {
        items.push({ key: uname, label: `${uname} (${cnt})` });
      }

      jobUserFiltersEl.innerHTML = '';
      for (const it of items) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'chip' + (selectedJobUser === it.key ? ' active' : '');
        btn.textContent = it.label;
        btn.addEventListener('click', () => {
          selectedJobUser = it.key;
          try { localStorage.setItem('jrcJobUser', selectedJobUser); } catch (e) {}
          renderJobUserFilters();
          renderJobs();
        });
        jobUserFiltersEl.appendChild(btn);
      }
    }

    function renderJobs() {
      if (!allJobs.length) {
        jobListEl.innerHTML = '<div class="sub">Henüz kayıtlı görev yok.</div>';
        return;
      }
      const byUser = allJobs.filter((j) => {
        if (selectedJobUser === '__ALL__') return true;
        if (selectedJobUser === '__ME__') return isSelfJob(j);
        if (selectedJobUser === '__KM__') return isKmJob(j);
        const uname = getJobUserName(j) || (j.user_id ? ('UID ' + j.user_id) : '');
        return uname === selectedJobUser;
      });
      const q = (jobSearchEl ? jobSearchEl.value : '').trim().toLocaleLowerCase('tr');
      const filtered = q ? byUser.filter((j) => {
        const emir = j.no ? ('emir' + j.no) : '';
        const decTool = j.decision && j.decision.tool ? j.decision.tool : (j.tool || '');
        const decModel = j.decision && j.decision.model ? j.decision.model : '';
        const haystack = [
          j.task || '',
          emir,
          decTool,
          decModel,
          decModel ? (decTool + ':' + decModel) : '',
          j.status || '',
          j.created_at || '',
          j.user_name || '',
          j.etiket || ''
        ].join(' ').toLocaleLowerCase('tr');
        return haystack.includes(q);
      }) : byUser;

      if (!filtered.length) {
        jobListEl.innerHTML = '<div class="sub">Eşleşen görev yok.</div>';
        return;
      }

      jobListEl.innerHTML = '';
      for (const j of filtered) {
        const div = document.createElement('div');
        div.className = 'job-item' + (j.id === activeJobId ? ' active' : '');
        const tDiv = document.createElement('div');
        tDiv.className = 'job-task';
        if (j.no) {
          const emirSpan = document.createElement('span');
          emirSpan.className = 'emir-tag';
          emirSpan.textContent = `emir${j.no}`;
          tDiv.appendChild(emirSpan);
        }
        tDiv.appendChild(document.createTextNode((j.dry_run ? '[DRY] ' : '') + (j.task || '')));
        const mDiv = document.createElement('div');
        mDiv.className = 'job-meta';
        const decTag = j.decision ? `${j.decision.tool}:${j.decision.model}` : (j.tool || 'auto');
        const stIcon = j.status === 'done' ? '✓' : (j.status === 'running' ? '⏳'
          : (j.status === 'queued' ? `🕒 #${j.queue_pos || '?'}`
          : (j.status === 'cancelled' ? (j.stopped_by_user ? '⛔' : '⊘') : '✗')));
        const uname = getJobUserName(j);
        const userSuffix = uname ? ` · 👤 ${uname}` : '';
        mDiv.textContent = `${stIcon} ${decTag} · ${(j.created_at || '').slice(5, 16)}${userSuffix}`;
        div.appendChild(tDiv);
        div.appendChild(mDiv);
        if (j.status === 'running') {
          const sBtn = document.createElement('button');
          sBtn.type = 'button';
          sBtn.className = 'chip danger';
          sBtn.textContent = '⛔ Durdur';
          sBtn.style.marginTop = '4px';
          sBtn.addEventListener('click', (ev) => { ev.stopPropagation(); stopJob(j.id); });
          div.appendChild(sBtn);
        } else if (j.status === 'queued') {
          const cBtn = document.createElement('button');
          cBtn.type = 'button';
          cBtn.className = 'chip';
          cBtn.textContent = '⊘ Sıradan çıkar';
          cBtn.style.marginTop = '4px';
          cBtn.addEventListener('click', (ev) => { ev.stopPropagation(); cancelJob(j.id); });
          div.appendChild(cBtn);
        }
        div.addEventListener('click', () => {
          activeJobId = j.id;
          startTimeMs = null;
          pollJob(j.id);
          loadJobs();
        });
        jobListEl.appendChild(div);
      }
    }

    if (jobSearchEl) {
      const syncJobSearchClear = () => {
        if (jobSearchClearEl) {
          jobSearchClearEl.style.display = jobSearchEl.value ? 'block' : 'none';
        }
      };
      jobSearchEl.addEventListener('input', () => {
        syncJobSearchClear();
        renderJobs();
      });
      jobSearchEl.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') {
          e.preventDefault();
          jobSearchEl.value = '';
          syncJobSearchClear();
          renderJobs();
        }
      });
      if (jobSearchClearEl) {
        jobSearchClearEl.addEventListener('click', () => {
          jobSearchEl.value = '';
          syncJobSearchClear();
          renderJobs();
          jobSearchEl.focus();
        });
      }
      syncJobSearchClear();
    }

    async function loadJobs() {
      try {
        const res = await fetch('/api/jobs', {
          headers: { 'X-JRC-Token': JRC_TOKEN }
        });
        const data = await res.json();
        if (data.ui_ver && data.ui_ver !== JRC_UI_VER) {
          location.reload();
          return;
        }
        allJobs = data.jobs || [];
        renderJobUserFilters();
        if (!activeJobId && allJobs[0] && allJobs[0].id) {
          activeJobId = allJobs[0].id;
          pollJob(activeJobId);
        }
        renderJobs();
      } catch (e) {
        jobListEl.innerHTML = '<div class="sub">Geçmiş yüklenemedi.</div>';
      }
    }

    document.getElementById('refreshJobsBtn').addEventListener('click', loadJobs);

    document.getElementById('runForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const task = taskEl.value.trim();
      if (!task) return;

      submitBtn.disabled = true;
      setStatus('running');
      updateJobActionButtons(null);
      decisionBox.style.display = 'none';
      outputEl.textContent = 'Görev başlatılıyor...';
      renderResult({
        status: 'running',
        no: null,
        task: task,
        tool: toolEl ? toolEl.value : 'agy',
        dry_run: dryRunEl.checked,
        output: '⏳ Görev başlatılıyor...'
      });
      startTimeMs = Date.now();
      jobTimer.textContent = '0.0 sn';

      try {
        const res = await fetch('/api/run', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-JRC-Token': JRC_TOKEN
          },
          body: JSON.stringify({
            task: task,
            tool: toolEl ? toolEl.value : 'agy',
            dry_run: dryRunEl.checked,
            attachments: attachedFiles.map(f => ({name: f.name, path: f.path}))
          })
        });
        const data = await res.json();
        if (!res.ok || !data.ok) {
          const errMsg = '✗ Hata: ' + (data.error || res.statusText);
          outputEl.textContent = errMsg;
          setStatus('error', 1);
          renderResult({
            status: 'error',
            task: task,
            tool: toolEl ? toolEl.value : 'agy',
            dry_run: dryRunEl.checked,
            exit_code: 1,
            result_output: errMsg
          });
          submitBtn.disabled = false;
          return;
        }
        activeJobId = data.id;
        attachedFiles = [];
        renderAttachList();
        updateJobActionButtons(data.status || 'running');
        submitBtn.disabled = false;
        if (data.no) {
          renderResult({
            status: data.status || 'running',
            no: data.no,
            queue_pos: data.queue_pos,
            task: task,
            tool: toolEl ? toolEl.value : 'agy',
            dry_run: dryRunEl.checked,
            output: data.status === 'queued'
              ? `🕒 Sırada bekliyor (#${data.queue_pos || '?'}). Önceki görev bitince otomatik başlayacak.`
              : '⏳ Görev başlatılıyor...'
          });
        }
        if (data.status === 'queued') {
          startTimeMs = null;
          jobTimer.textContent = '';
          taskEl.value = '';
          updateCancelVisibility();
        }
        loadJobs();
        pollJob(data.id);
      } catch (err) {
        const errMsg = '✗ İstek hatası: ' + err;
        outputEl.textContent = errMsg;
        setStatus('error', 1);
        renderResult({
          status: 'error',
          task: task,
          tool: toolEl ? toolEl.value : 'agy',
          dry_run: dryRunEl.checked,
          exit_code: 1,
          result_output: errMsg
        });
        submitBtn.disabled = false;
      }
    });

    loadJobs();
    setInterval(loadJobs, 5000);

    // ── Token Harcama Sekmesi ───────────────────────────────────────────────
    function esc(s) {
      return String(s ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
    }

    let tkVeri = null, tkDonem = 'bugun', tkOlcu = 'toplam';
    const TK_RENK = ['#3b82f6', '#e07a1f', '#1e9e4a', '#a855f7', '#ef4444', '#06b6d4', '#eab308'];
    const TK_DIGER = '#8b949e';
    const TK_MOTOR = { claude: 'Claude Code', agy: 'Antigravity (agy)', api: 'Doğrudan API' };
    const TK_DONEM = { '5s': 'son 5 saat', bugun: 'bugün', '7g': 'son 7 gün', '30g': 'son 30 gün', tum: 'tüm kayıt' };

    function tkSayi(n) {
      n = Number(n || 0);
      for (const [s, e] of [[1e9, ' Mr'], [1e6, ' M'], [1e3, ' B']]) {
        if (n >= s) {
          return (n / s).toLocaleString('tr-TR', {
            maximumFractionDigits: n / s >= 100 ? 0 : n / s >= 10 ? 1 : 2
          }) + e;
        }
      }
      return String(Math.round(n));
    }
    const tkUsd = n => '$' + Number(n || 0).toLocaleString('tr-TR', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    const tkTam = n => Number(n || 0).toLocaleString('tr-TR');

    function tkRenkler() {
      const buyuk = l => (l || []).slice().sort((a, b) => b.toplam - a.toplam);
      const p30 = (tkVeri.pencereler && tkVeri.pencereler['30g'] && tkVeri.pencereler['30g'].model) || [];
      const ptum = (tkVeri.pencereler && tkVeri.pencereler.tum && tkVeri.pencereler.tum.model) || [];
      const sira = buyuk(p30).concat(buyuk(ptum)).map(m => m.model);
      const r = {};
      let i = 0;
      for (const m of sira) {
        if (!(m in r)) r[m] = i < TK_RENK.length ? TK_RENK[i++] : TK_DIGER;
      }
      return r;
    }

    function tokenCiz() {
      if (!tkVeri || !tkVeri.pencereler) return;
      const v = tkVeri, w = v.pencereler[tkDonem], t = w.toplam, renk = tkRenkler();
      const yasEl = document.getElementById('tkYas');
      yasEl.textContent = (v.yas_dk < 1 ? 'az önce güncellendi' : `${v.yas_dk} dk önce güncellendi`) + (v.ilk_kayit ? ` · ilk kayıt ${v.ilk_kayit}` : '');
      yasEl.className = 'badge' + (v.yas_dk > 20 ? ' yellow' : ' green');

      const kpi = (ad, deger, alt) => `<div class="kutu"><small>${ad}</small><b>${deger}</b>${alt ? `<small>${alt}</small>` : ''}</div>`;
      document.getElementById('tkKpi').innerHTML =
        kpi('Toplam token', tkSayi(t.toplam), tkTam(t.toplam)) +
        kpi('Çıktı', tkSayi(t.cikti), 'üretilen') +
        kpi('Girdi', tkSayi(t.girdi), 'önbelleksiz') +
        kpi('Önbellek okuma', tkSayi(t.onbellek_okuma), 'ucuz tekrar okuma') +
        kpi('Önbellek yazma', tkSayi(t.onbellek_yazma), '') +
        kpi('Çağrı', tkTam(t.cagri), 'API cevabı') +
        kpi('API eşdeğeri', tkUsd(t.usd), 'liste fiyatıyla');

      const pay = (n, c) => `<div class="tk-pay"><i style="width:${t.toplam ? Math.max(1, n / t.toplam * 100).toFixed(1) : 0}%${c ? ';background:' + c : ''}"></i></div>`;
      document.getElementById('tkMotorlar').innerHTML = ['claude', 'agy', 'api'].map(k => {
        const m = w.motor[k] || { toplam: 0, cikti: 0, cagri: 0, usd: 0 };
        return `<div class="tk-motor"><h4><span>${TK_MOTOR[k]}</span><span>%${t.toplam ? (m.toplam / t.toplam * 100).toLocaleString('tr-TR', { maximumFractionDigits: 1 }) : 0}</span></h4>
          <b>${tkSayi(m.toplam)}</b>${pay(m.toplam)}<small>çıktı ${tkSayi(m.cikti)} · ${tkTam(m.cagri)} çağrı · ${k === 'agy' ? 'abonelik (fiyat yok)' : tkUsd(m.usd)}</small></div>`;
      }).join('');

      document.getElementById('tkModelRozet').textContent = TK_DONEM[tkDonem];
      document.getElementById('tkModeller').innerHTML = w.model.length
        ? `<table class="tk-tablo"><thead><tr><th>Model</th><th>Motor</th><th class="s">Çağrı</th><th class="s">Girdi</th><th class="s">Çıktı</th><th class="s">Önb. okuma</th><th class="s">Önb. yazma</th><th class="s">Toplam</th><th>Pay</th><th class="s">API eşd.</th></tr></thead><tbody>` +
          w.model.map(m => `<tr><td><i class="tk-nokta" style="background:${renk[m.model] || TK_DIGER}"></i><b>${esc(m.model)}</b></td><td>${esc(m.motor)}</td><td class="s">${tkTam(m.cagri)}</td><td class="s">${tkSayi(m.girdi)}</td><td class="s">${tkSayi(m.cikti)}</td><td class="s">${tkSayi(m.onbellek_okuma)}</td><td class="s">${tkSayi(m.onbellek_yazma)}</td><td class="s"><b>${tkSayi(m.toplam)}</b></td><td class="pay">${pay(m.toplam, renk[m.model])}</td><td class="s">${m.motor === 'agy' ? '–' : tkUsd(m.usd)}</td></tr>`).join('') +
          '</tbody></table>'
        : '<div class="sub">Bu dönemde kayıt yok.</div>';

      const gunler = v.gunluk || [], deger = x => Number(x[tkOlcu] || 0), yaz = n => tkOlcu === 'usd' ? tkUsd(n) : tkSayi(n);
      const gunToplam = g => Object.values(g.modeller).reduce((a, x) => a + deger(x), 0);
      const tepe = Math.max(...gunler.map(gunToplam), 0);
      const gorunen = new Set();
      document.getElementById('tkGrafik').innerHTML = tepe
        ? `<div class="tk-grafik">` + gunler.map(g => {
            const top = gunToplam(g), parcalar = Object.entries(g.modeller).filter(([, x]) => deger(x) > 0).sort((a, b) => deger(b[1]) - deger(a[1]));
            parcalar.forEach(([m]) => gorunen.add(m));
            const ipucu = `${g.gun.slice(8)}.${g.gun.slice(5, 7)} · ${yaz(top)}\\n` + parcalar.map(([m, x]) => `${m}: ${yaz(deger(x))}`).join('\\n');
            return `<div class="tk-sutun" title="${esc(ipucu)}">` + parcalar.map(([m, x]) => `<i style="height:${(deger(x) / tepe * 100).toFixed(2)}%;background:${renk[m] || TK_DIGER}"></i>`).join('') + '</div>';
          }).join('') +
          `</div><div class="tk-eksen">` + gunler.map((g, i) => `<span>${(gunler.length - 1 - i) % 5 === 0 ? g.gun.slice(8) + '.' + g.gun.slice(5, 7) : ''}</span>`).join('') + `</div>` +
          `<div class="tk-lejant"><span>En yüksek gün: <b>${yaz(tepe)}</b></span>` + Object.keys(renk).filter(m => gorunen.has(m)).map(m => `<span><i class="tk-nokta" style="background:${renk[m]}"></i>${esc(m)}</span>`).join('') + '</div>'
        : '<div class="sub">Son 30 günde kayıt yok.</div>';

      document.getElementById('tkKaynaklar').innerHTML = w.kaynak.length
        ? `<table class="tk-tablo"><thead><tr><th>Kaynak</th><th>Motor</th><th class="s">Toplam</th><th class="s">Çıktı</th><th class="s">API eşd.</th></tr></thead><tbody>` +
          w.kaynak.slice(0, 15).map(k => `<tr><td><b>${esc(k.kaynak)}</b></td><td>${esc(k.motor)}</td><td class="s">${tkSayi(k.toplam)}</td><td class="s">${tkSayi(k.cikti)}</td><td class="s">${k.motor === 'agy' ? '–' : tkUsd(k.usd)}</td></tr>`).join('') + '</tbody></table>'
        : '<div class="sub">Kayıt yok.</div>';

      const o = v.oturumlar || [];
      document.getElementById('tkOturumRozet').textContent = `son ${o.length}`;
      document.getElementById('tkOturumlar').innerHTML = o.length
        ? `<table class="tk-tablo"><thead><tr><th>Zaman</th><th>Emir / oturum</th><th>Proje</th><th>Model</th><th class="s">Çağrı</th><th class="s">Toplam</th><th class="s">Çıktı</th><th class="s">API eşd.</th></tr></thead><tbody>` +
          o.map(x => `<tr><td style="white-space:nowrap">${esc(x.basla)}${x.sure_dk ? ` <small>· ${x.sure_dk} dk</small>` : ''}</td><td class="baslik" title="${esc(x.baslik || '')}">${esc(x.baslik || '(' + x.oturum + ')')}</td><td>${esc(x.proje)}</td><td>${x.modeller.map(m => `<i class="tk-nokta" style="background:${renk[m] || TK_DIGER}" title="${esc(m)}"></i>`).join('')}${esc(x.modeller.map(m => m.replace(/^claude-/, '')).join(', '))}</td><td class="s">${tkTam(x.cagri)}</td><td class="s"><b>${tkSayi(x.toplam)}</b></td><td class="s">${tkSayi(x.cikti)}</td><td class="s">${tkUsd(x.usd)}</td></tr>`).join('') +
          '</tbody></table>'
        : '<div class="sub">Oturum yok.</div>';

      const kotaZaman = ts => new Date(ts * 1000).toLocaleString('tr-TR', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
      const kotaSaat = ts => new Date(ts * 1000).toLocaleTimeString('tr-TR', { hour: '2-digit', minute: '2-digit' });
      const kalanSure = iso => {
        const ms = new Date(iso) - Date.now();
        if (!(ms > 0)) return 'yenileniyor';
        const g = Math.floor(ms / 864e5), s = Math.floor(ms % 864e5 / 36e5), d = Math.floor(ms % 36e5 / 6e4);
        return g ? `${g}g ${s}s` : s ? `${s}s ${d}dk` : `${d}dk`;
      };

      const q = v.agy_kota;
      const p5 = v.agy_5s_pencere;
      const p5Html = p5
        ? (() => {
            const yuzde = p5.yaklasik_yuzde != null ? Math.round(p5.yaklasik_yuzde) : null;
            const bar = yuzde != null ? Math.min(100, Math.max(0, yuzde)) : 0;
            const renkBar = yuzde != null && yuzde > 80 ? 'var(--red)' : 'var(--accent, #2563eb)';
            const ref = p5.gecmis_dilim
              ? `geçmiş ${p5.gecmis_dilim} dilim · ort ${tkSayi(p5.gecmis_ort)} · maks ${tkSayi(p5.gecmis_maks)}`
              : 'geçmiş dilim verisi yok';
            return `<div style="border-top:1px solid var(--border);margin-top:8px;padding-top:6px">` +
              `<div class="hm-satir"><span>5 saatlik (Claude penceresi)</span><b>${yuzde != null ? `yaklaşık %${yuzde}` : 'yaklaşık —'}</b></div>` +
              `<div class="tk-pay"><i style="width:${bar}%;background:${renkBar}"></i></div>` +
              `<small class="sub" style="display:block;margin-top:2px">${esc(kotaZaman(p5.basla))} – ${esc(kotaSaat(p5.bitis))} · ${tkSayi(p5.toplam)} token (${tkTam(p5.cagri)} çağrı) · ${esc(ref)}</small>` +
              `</div>`;
          })()
        : `<div style="border-top:1px solid var(--border);margin-top:8px;padding-top:6px"><div class="hm-satir"><span>5 saatlik (Claude penceresi)</span><span class="sub">Claude penceresi yok</span></div></div>`;
      document.getElementById('tkKota').innerHTML = (q && (q.gruplar || []).length
        ? q.gruplar.map(g => `<div style="font-weight:700;font-size:13px;margin:4px 0">${esc(g.ad || '')}</div>` + g.kovalar.map(b => {
            const kalan = Math.round((b.kalan || 0) * 100);
            return `<div class="hm-satir"><span>${esc((b.ad || '').replace(' Remaining', '').replace('Weekly Limit', 'Haftalık').replace('Five Hour Limit', '5 saatlik'))}</span><b>%${kalan} kaldı</b></div><div class="tk-pay"><i style="width:${kalan}%;background:${kalan < 20 ? 'var(--red)' : 'var(--green)'}"></i></div>`;
          }).join('')).join('') + `<small class="sub">ölçüm: ${kotaZaman(q.zaman)} (jrc usage)</small>`
        : '<div class="sub">Kota ölçümü yok (jrc usage).</div>') + p5Html;

      const cq = v.claude_kota;
      document.getElementById('tkClaudeKota').innerHTML = cq && (cq.kovalar || []).length
        ? (cq.plan ? `<div style="font-weight:700;font-size:13px;margin:4px 0">Claude ${esc(String(cq.plan).toUpperCase())}</div>` : '') +
          cq.kovalar.map(b => {
            const kalan = Math.round((b.kalan || 0) * 100);
            const sifir = b.sifirlanma ? `<small class="sub" style="display:block;margin:-2px 0 6px">sıfırlanma: ${esc(kotaZaman(new Date(b.sifirlanma) / 1000))} (${kalanSure(b.sifirlanma)})</small>` : '';
            return `<div class="hm-satir"><span>${esc(b.ad)}</span><b>%${kalan} kaldı</b></div><div class="tk-pay"><i style="width:${kalan}%;background:${kalan < 20 ? 'var(--red)' : 'var(--green)'}"></i></div>${sifir}`;
          }).join('') + `<small class="sub">ölçüm: ${kotaZaman(cq.zaman)} (claude /usage)</small>`
        : '<div class="sub">Claude kota ölçümü yok (Yenile ile çekilir).</div>';

      document.getElementById('tkNot').innerHTML =
        'Kayıt: Claude Code oturumlarının gerçek <code>usage</code> sayaçları (jrc, botlar, elle açılan tüm oturumlar) + maliyet defterindeki agy ve doğrudan API çağrıları. ' +
        'Kalıcı defter bu bilgisayarda <code>~/.cache/jroute/tokens.db</code>; 5 dakikada bir ve her jrc görevinden sonra güncellenir. ' +
        '<b>API eşdeğeri</b> liste fiyatıyla hesaptır, Claude aboneliğinde ayrıca ödenmez; agy için liste fiyatı yoktur. ' +
        "agy'de yalnız token sayacı dönen çağrılar (Telegram ajanı, proxy) görünür; terminalde etkileşimli agy oturumları sayaç vermez.";
    }

    function kotaSeritCiz(v) {
      const el = document.getElementById('kotaSerit');
      if (!el) return;
      const isWeekly = ad => /haftal[ıi]k|weekly|week/i.test(String(ad || ''));
      const claudeKova = v && v.claude_kota && Array.isArray(v.claude_kota.kovalar)
        ? (v.claude_kota.kovalar.find(b => b && b.ad === 'Haftalık') || v.claude_kota.kovalar.find(b => isWeekly(b && b.ad)))
        : null;
      let agyKova = null;
      const isAgyTahmini = b => Boolean(b && (b.tahmini || /haftal[ıi]k\\s*\\(tahmini\\)/i.test(String(b.ad || ''))));
      if (v && v.agy_kota && Array.isArray(v.agy_kota.gruplar)) {
        for (const g of v.agy_kota.gruplar) {
          if (g && Array.isArray(g.kovalar)) {
            const est = g.kovalar.find(isAgyTahmini);
            if (est) { agyKova = est; break; }
          }
        }
        if (!agyKova) {
          for (const g of v.agy_kota.gruplar) {
            if (g && Array.isArray(g.kovalar)) {
              const hit = g.kovalar.find(b => isWeekly(b && b.ad));
              if (hit) { agyKova = hit; break; }
            }
          }
        }
      }
      const formatReset = raw => {
        if (raw == null || raw === '') return '';
        let dt = null;
        if (typeof raw === 'number' || /^\\d+(\\.\\d+)?$/.test(String(raw).trim())) {
          const num = Number(raw);
          if (!isNaN(num)) dt = new Date(num < 1e12 ? num * 1000 : num);
        } else {
          dt = new Date(raw);
        }
        if (!dt || isNaN(dt.getTime())) return '';
        const s = dt.toLocaleString('en-US', {
          timeZone: 'Europe/Istanbul',
          month: 'short',
          day: 'numeric',
          hour: 'numeric',
          minute: '2-digit'
        }).replace(/\\s*(AM|PM)$/i, (_, p) => p.toLowerCase());
        return `Resets ${s} (Europe/Istanbul)`;
      };
      const sutun = (etiket, kova) => {
        if (!kova) {
          return `<div class="ks-col"><div class="ks-title">${etiket}</div><div class="ks-row"><span class="ks-pct">—</span></div></div>`;
        }
        let kalan = null;
        if (kova.kalan != null && !isNaN(Number(kova.kalan))) {
          kalan = Math.min(100, Math.max(0, Math.round(Number(kova.kalan) * 100)));
        } else if (kova.kullanilan != null && !isNaN(Number(kova.kullanilan))) {
          kalan = Math.min(100, Math.max(0, Math.round(100 - Number(kova.kullanilan))));
        }
        if (kalan == null) {
          return `<div class="ks-col"><div class="ks-title">${etiket}</div><div class="ks-row"><span class="ks-pct">—</span></div></div>`;
        }
        const renk = kalan < 20 ? 'var(--red)' : 'var(--green)';
        const resetTxt = formatReset(kova.sifirlanma);
        return `<div class="ks-col">`
          + `<div class="ks-title">${etiket}</div>`
          + `<div class="ks-row"><span class="tk-pay"><i style="width:${kalan}%;background:${renk}"></i></span><span class="ks-pct">%${kalan} kaldı</span></div>`
          + `<div class="ks-reset">${resetTxt || '—'}</div>`
          + `</div>`;
      };
      const agyEtiket = isAgyTahmini(agyKova) ? 'AGY Current week (tahmini)' : 'AGY Current week';
      el.innerHTML = sutun('CLAUDE Current week (all models)', claudeKova) + sutun(agyEtiket, agyKova);
    }

    async function tokenGetir(refresh = false) {
      try {
        const res = await fetch(refresh ? '/api/tokens?refresh=1' : '/api/tokens', {
          headers: { 'X-JRC-Token': JRC_TOKEN }
        });
        const v = await res.json();
        if (!res.ok || !v.zaman) {
          document.getElementById('tkKpi').innerHTML = '<div class="sub">Token defteri henüz yazılmadı (jrc tokens).</div>';
          kotaSeritCiz(null);
          return;
        }
        tkVeri = v;
        kotaSeritCiz(v);
        tokenCiz();
      } catch (e) {
        document.getElementById('tkKpi').innerHTML = '<div class="sub">Token verisi okunamadı.</div>';
      }
    }

    document.querySelectorAll('#tkDonem button').forEach(b => b.addEventListener('click', () => {
      tkDonem = b.dataset.d;
      document.querySelectorAll('#tkDonem button').forEach(x => x.classList.toggle('aktif', x === b));
      if (tkVeri) tokenCiz();
    }));

    document.querySelectorAll('#tkOlcu button').forEach(b => b.addEventListener('click', () => {
      tkOlcu = b.dataset.o;
      document.querySelectorAll('#tkOlcu button').forEach(x => x.classList.toggle('aktif', x === b));
      if (tkVeri) tokenCiz();
    }));

    document.getElementById('tkYenile').addEventListener('click', () => tokenGetir(true));

    let nfVeri = null;
    let nfBot = '';
    let nfScope = 'mine';
    const NF_SEEN_KEY = 'jrc_notif_last_seen_ts';

    function nfEsc(s) {
      return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    }

    function nfFormatText(txt) {
      const esc = nfEsc(txt || '');
      return esc.replace(/(https?:\\/\\/[^\\s<]+)/g, url => `<a href="${url}" target="_blank" rel="noopener noreferrer">${url}</a>`);
    }

    function nfBotBadgeClass(bot) {
      const b = String(bot || '').toLowerCase();
      if (b === 'peribot') return 'cyan';
      if (b === 'eretnabot') return 'green';
      if (b === 'hermes') return 'yellow';
      if (b === 'geocubot') return 'red';
      return '';
    }

    function nfUpdateBadge() {
      const badgeEl = document.getElementById('tabNotifBadge');
      if (!badgeEl || !nfVeri || !Array.isArray(nfVeri.notifications)) return;
      const lastSeen = parseFloat(localStorage.getItem(NF_SEEN_KEY) || '0') || 0;
      const unread = nfVeri.notifications.filter(n => (n.ts || 0) > lastSeen).length;
      if (unread > 0) {
        badgeEl.style.display = 'inline-flex';
        badgeEl.textContent = String(unread);
      } else {
        badgeEl.style.display = 'none';
      }
    }

    function markNotifsRead() {
      if (!nfVeri || !Array.isArray(nfVeri.notifications) || !nfVeri.notifications.length) return;
      const maxTs = Math.max(...nfVeri.notifications.map(n => n.ts || 0));
      if (maxTs > 0) {
        localStorage.setItem(NF_SEEN_KEY, String(maxTs));
        nfUpdateBadge();
        notifsCiz();
      }
    }

    function notifsCiz() {
      const listEl = document.getElementById('nfList');
      const countEl = document.getElementById('nfSayiRozet');
      const botsEl = document.getElementById('nfBotFilter');
      if (!nfVeri || !Array.isArray(nfVeri.notifications)) return;

      if (botsEl && Array.isArray(nfVeri.bots)) {
        const btns = ['<button type="button" data-bot="" class="' + (nfBot === '' ? 'aktif' : '') + '">Tümü</button>'];
        for (const b of nfVeri.bots) {
          btns.push(`<button type="button" data-bot="${nfEsc(b)}" class="${nfBot === b ? 'aktif' : ''}">${nfEsc(b)}</button>`);
        }
        botsEl.innerHTML = btns.join('');
        botsEl.querySelectorAll('button').forEach(btn => {
          btn.addEventListener('click', () => {
            nfBot = btn.dataset.bot || '';
            notifsGetir();
          });
        });
      }

      const items = nfVeri.notifications;
      if (countEl) countEl.textContent = `${items.length} kayıt`;
      nfUpdateBadge();

      if (!items.length) {
        listEl.innerHTML = '<div class="card sub">Bu filtrede bildirim bulunamadı.</div>';
        return;
      }

      const lastSeen = parseFloat(localStorage.getItem(NF_SEEN_KEY) || '0') || 0;
      listEl.innerHTML = items.map(n => {
        const isUnread = (n.ts || 0) > lastSeen;
        const botCls = nfBotBadgeClass(n.bot);
        const serviceLabel = n.service || n.bot || 'Servis';
        const kindBadge = n.kind === 'HATA' ? '<span class="badge red">HATA</span>'
          : (n.kind === 'GELEN' ? '<span class="badge purple">✍️ YAZILAN</span>' : '');
        let attHtml = '';
        if (n.attachment) {
          const encPath = encodeURIComponent(n.attachment);
          const fileUrl = '/api/notif-file?path=' + encPath;
          const dlUrl = fileUrl + '&download=1';
          if (!n.attachment_exists) {
            attHtml = `<div class="nf-att"><span class="nf-att-name">📎 ${nfEsc(n.attachment_name || n.attachment)}</span><span class="sub">(dosya bulunamadı)</span></div>`;
          } else if (n.attachment_is_image) {
            attHtml = `<div class="nf-att">
              <img class="nf-att-thumb" src="${fileUrl}" alt="${nfEsc(n.attachment_name || 'görsel')}" data-full="${fileUrl}" data-name="${nfEsc(n.attachment)}" />
              <span class="nf-att-name">${nfEsc(n.attachment_name || n.attachment)}</span>
              <button type="button" class="chip nf-open-img" data-full="${fileUrl}" data-name="${nfEsc(n.attachment)}">🖼 Aç</button>
              <a class="chip" href="${dlUrl}" download>⬇ İndir</a>
            </div>`;
          } else {
            attHtml = `<div class="nf-att">
              <span class="nf-att-name">📄 ${nfEsc(n.attachment_name || n.attachment)}</span>
              <a class="chip" href="${fileUrl}" target="_blank" rel="noopener noreferrer">📄 Aç</a>
              <a class="chip" href="${dlUrl}" download>⬇ İndir</a>
            </div>`;
          }
        }
        const gelen = n.kind === 'GELEN';
        return `<div class="nf-card${isUnread ? ' unread' : ''}${gelen ? ' gelen' : ''}">
          <div class="nf-service${gelen ? ' purple' : (botCls ? ' ' + botCls : '')}">${gelen ? '✍️' : '📨'} ${nfEsc(serviceLabel)}</div>
          <div class="nf-head">
            <div class="nf-meta">
              ${kindBadge}
              <span class="sub">${nfEsc(n.recipient)}</span>
            </div>
            <span class="nf-time">${nfEsc(n.time)}</span>
          </div>
          <div class="nf-body">${nfFormatText(n.text || '(yalnızca belge)')}</div>
          ${attHtml}
        </div>`;
      }).join('');

      listEl.querySelectorAll('.nf-att-thumb, .nf-open-img').forEach(el => {
        el.addEventListener('click', () => openImageLightbox(el.dataset.full, el.dataset.name));
      });
    }

    async function notifsGetir() {
      try {
        const params = new URLSearchParams({ limit: '100', scope: nfScope });
        if (nfBot) params.set('bot', nfBot);
        const res = await fetch('/api/notifs?' + params.toString(), {
          headers: { 'X-JRC-Token': JRC_TOKEN }
        });
        const v = await res.json();
        if (!res.ok || !v.ok) return;
        nfVeri = v;
        notifsCiz();
      } catch (e) {
        const listEl = document.getElementById('nfList');
        if (listEl) listEl.innerHTML = '<div class="card sub">Bildirimler yüklenemedi.</div>';
      }
    }

    document.getElementById('nfYenile').addEventListener('click', () => notifsGetir());
    document.getElementById('nfOkunduBtn').addEventListener('click', () => markNotifsRead());
    document.getElementById('nfScope').addEventListener('change', (e) => {
      nfScope = e.target.value || 'mine';
      notifsGetir();
    });

    let cronVeri = null;
    let cronSubTab = '24h';

    function escCron(s) {
      return String(s == null ? '' : s)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
    }

    function cronCiz() {
      const box = document.getElementById('cronContent');
      const badge = document.getElementById('cronSummaryBadge');
      if (!box) return;
      if (!cronVeri || !cronVeri.ok) {
        box.innerHTML = '<div class="card sub">Cron verisi alınamadı.</div>';
        return;
      }
      const sm = cronVeri.summary || {};
      if (badge) {
        badge.textContent = `Toplam ${sm.total_jobs || 0} cron · 24s: ${sm.hourly_24h_runs || 0} çalışma · Güncelleme: ${cronVeri.generated_at || ''}`;
      }
      document.querySelectorAll('#cronSubTabs .cron-subtab').forEach(b => {
        b.classList.toggle('active', b.dataset.crontab === cronSubTab);
      });

      if (cronSubTab === '24h') {
        const hours = cronVeri.hours_24 || [];
        if (!hours.length) {
          box.innerHTML = '<div class="card sub">Önümüzdeki 24 saatte planlı cron işi bulunamadı.</div>';
          return;
        }
        let html = '<div class="cron-hours-grid">';
        for (const h of hours) {
          const curCls = h.is_current ? ' current' : '';
          const curTag = h.is_current ? ' <span class="badge cyan" style="font-size:10.5px;padding:1px 6px;">Şimdi</span>' : '';
          html += `<div class="cron-hour-card${curCls}">`;
          html += `<div class="cron-hour-head">`;
          html += `<div class="cron-hour-title">🕒 ${escCron(h.hour_label)}${curTag}</div>`;
          html += `<div class="sub" style="font-size:11.5px;">${escCron(h.date_label)} · <strong>${h.count || 0}</strong> iş</div>`;
          html += `</div>`;
          if (!h.items || !h.items.length) {
            html += `<div class="sub" style="font-size:12px;padding:4px 2px;">Bu saatte planlı cron işi yok.</div>`;
          } else {
            html += '<div class="cron-item-list">';
            for (const it of h.items) {
              const srcTag = it.source === 'systemd' ? ' <span class="badge" style="font-size:10px;padding:0 5px;">systemd</span>' : '';
              html += `<div class="cron-item">`;
              html += `<div class="cron-time">${escCron(it.time)}</div>`;
              html += `<div class="cron-desc">${escCron(it.desc)}${srcTag}<div class="cron-meta">${escCron(it.schedule)}</div></div>`;
              html += `</div>`;
            }
            html += '</div>';
          }
          html += `</div>`;
        }
        html += '</div>';
        box.innerHTML = html;
        return;
      }

      const ft = (cronVeri.freq_tabs || {})[cronSubTab];
      if (!ft) {
        box.innerHTML = '<div class="card sub">Bu aralık için veri yok.</div>';
        return;
      }
      let html = '<div class="card" style="margin-bottom:12px;">';
      html += `<div style="font-weight:700;font-size:13.5px;margin-bottom:8px;">${escCron(ft.label)} — Aktif İşler (${(ft.jobs || []).length})</div>`;
      if (!ft.jobs || !ft.jobs.length) {
        html += '<div class="sub">Bu sıklıkta çalışan cron işi yok.</div>';
      } else {
        html += '<div class="cron-jobs-box">';
        for (const j of ft.jobs) {
          html += `<div class="cron-job-pill"><code>${escCron(j.schedule)}</code>${escCron(j.desc)}</div>`;
        }
        html += '</div>';
      }
      html += '</div>';

      const slots = ft.slots || [];
      if (!slots.length) {
        html += '<div class="card sub">Önümüzdeki 1 saatte bu aralıkta planlı çalışma yok.</div>';
      } else {
        html += '<div class="cron-hours-grid">';
        for (const sl of slots) {
          html += `<div class="cron-hour-card">`;
          html += `<div class="cron-hour-head"><div class="cron-hour-title">⏱️ ${escCron(sl.time)}</div><div class="sub" style="font-size:11.5px;"><strong>${sl.count || 0}</strong> iş</div></div>`;
          html += '<div class="cron-item-list">';
          for (const it of sl.items) {
            html += `<div class="cron-item"><div class="cron-time">${escCron(sl.time)}</div><div class="cron-desc">${escCron(it.desc)}<div class="cron-meta">${escCron(it.schedule)}</div></div></div>`;
          }
          html += '</div></div>';
        }
        html += '</div>';
      }
      box.innerHTML = html;
    }

    async function cronGetir() {
      try {
        const res = await fetch('/api/cron', { headers: { 'X-JRC-Token': JRC_TOKEN } });
        const v = await res.json();
        if (!res.ok || !v.ok) return;
        cronVeri = v;
        cronCiz();
      } catch (e) {
        const box = document.getElementById('cronContent');
        if (box) box.innerHTML = '<div class="card sub">Cron takvimi yüklenemedi.</div>';
      }
    }

    document.getElementById('cronYenile').addEventListener('click', () => cronGetir());
    document.querySelectorAll('#cronSubTabs .cron-subtab').forEach(b => {
      b.addEventListener('click', () => {
        cronSubTab = b.dataset.crontab || '24h';
        cronCiz();
      });
    });

    function switchTab(tab, updateHash = true) {
      const valid = ['console', 'cron', 'tokens', 'notifs'];
      const target = valid.includes(tab) ? tab : 'console';
      document.querySelectorAll('#mainTabs .nav-tab').forEach(b => {
        b.classList.toggle('active', b.dataset.tab === target);
      });
      document.getElementById('consolePanel').style.display = target === 'console' ? '' : 'none';
      document.getElementById('cronPanel').style.display = target === 'cron' ? 'block' : 'none';
      document.getElementById('tokenPanel').style.display = target === 'tokens' ? 'block' : 'none';
      document.getElementById('notifPanel').style.display = target === 'notifs' ? 'block' : 'none';
      if (updateHash) {
        const h = target === 'console' ? '' : ('#' + target);
        if (location.hash !== h) {
          history.replaceState(null, '', location.pathname + h);
        }
      }
      if (target === 'cron') cronGetir();
      if (target === 'tokens') tokenGetir(false);
      if (target === 'notifs') notifsGetir();
    }

    document.querySelectorAll('#mainTabs .nav-tab').forEach(b => {
      b.addEventListener('click', () => switchTab(b.dataset.tab, true));
    });

    function syncHashTab() {
      const h = decodeURIComponent(location.hash.replace(/^#\\/?/, '')).toLowerCase();
      if (h === 'cron' || h === 'crons') {
        switchTab('cron', false);
      } else if (h === 'tokens' || h === 'token' || h === 'hermes-token') {
        switchTab('tokens', false);
      } else if (h === 'notifs' || h === 'notif' || h === 'bildirimler') {
        switchTab('notifs', false);
      } else if (h === 'console' || h === '') {
        switchTab('console', false);
      }
    }
    window.addEventListener('hashchange', syncHashTab);

    let currentFastMode = true;
    const fastToggleBtn = document.getElementById('fastToggle');

    function renderFastToggle(on) {
      currentFastMode = Boolean(on);
      if (!fastToggleBtn) return;
      fastToggleBtn.classList.toggle('on', currentFastMode);
      fastToggleBtn.textContent = currentFastMode ? '🚀 Hızlı · Neon (Low)' : '🐢 Yavaş · Orchestrator (Carbon)';
    }

    async function loadFastMode() {
      try {
        const res = await fetch('/api/fast', { headers: { 'X-JRC-Token': JRC_TOKEN } });
        if (!res.ok) return;
        const data = await res.json();
        if (data && data.ok) renderFastToggle(data.fast_mode);
      } catch (e) {}
    }

    if (fastToggleBtn) {
      fastToggleBtn.addEventListener('click', async () => {
        try {
          const res = await fetch('/api/fast', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-JRC-Token': JRC_TOKEN },
            body: JSON.stringify({ on: !currentFastMode })
          });
          if (!res.ok) return;
          const data = await res.json();
          if (data && data.ok) renderFastToggle(data.fast_mode);
        } catch (e) {}
      });
    }

    loadFastMode();
    tokenGetir(false);
    notifsGetir();
    setInterval(() => notifsGetir(), 15000);
    syncHashTab();
  </script>
</body>
</html>
"""


_HERMES_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_HERMES_LOGS_DIR = os.path.join(_HERMES_BASE_DIR, "logs")
_HERMES_BLOG_STATE = os.path.join(_HERMES_LOGS_DIR, "hermes_setenay_blog_state.json")
_HERMES_SIRALI_STATE = os.path.join(_HERMES_LOGS_DIR, "hermes_sirali_paylasim_state.json")
_HERMES_YT_STATE = os.path.join(_HERMES_LOGS_DIR, "setenay_youtube_yukleme.json")
_HERMES_PAGES_FILE = os.path.join(_HERMES_BASE_DIR, "projeler", "odoo", "sosyalmedya_sayfalar.json")
_TR_GUNLER = ["Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar"]


def _read_json_safe(path: str) -> Any:
    try:
        if not os.path.isfile(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _hermes_page_list() -> list[dict[str, str]]:
    data = _read_json_safe(_HERMES_PAGES_FILE)
    if not isinstance(data, dict):
        return []
    raw = data.get("sayfalar")
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    for item in raw:
        if isinstance(item, dict) and item.get("id"):
            out.append({
                "id": str(item.get("id")),
                "name": str(item.get("ad") or item.get("name") or item.get("id")),
            })
    return out


def _hermes_blog_data() -> dict[str, Any]:
    data = _read_json_safe(_HERMES_BLOG_STATE)
    posts_out: list[dict[str, Any]] = []
    next_idx = None
    if isinstance(data, dict):
        next_idx = data.get("next_index")
        raw_posts = data.get("posts")
        if isinstance(raw_posts, list):
            for p in raw_posts:
                if not isinstance(p, dict):
                    continue
                posts_out.append({
                    "title": str(p.get("title") or ""),
                    "date": str(p.get("date") or ""),
                    "category": str(p.get("category") or ""),
                    "slug": str(p.get("slug") or ""),
                    "excerpt": str(p.get("excerpt") or ""),
                    "product_handle": str(p.get("product_handle") or ""),
                })
    posts_out.sort(key=lambda x: x.get("date") or "", reverse=True)
    return {
        "ok": True,
        "count": len(posts_out),
        "next_index": next_idx,
        "posts": posts_out,
        "source": "logs/hermes_setenay_blog_state.json",
    }


def _hermes_sosyal_data() -> dict[str, Any]:
    pages_map = {p["id"]: p["name"] for p in _hermes_page_list()}
    items: list[dict[str, Any]] = []

    # Facebook: logs/hermes_sirali_paylasim_state.json -> recent_posts
    fb_count = 0
    fb_data = _read_json_safe(_HERMES_SIRALI_STATE)
    if isinstance(fb_data, dict):
        recent = fb_data.get("recent_posts")
        if isinstance(recent, dict):
            for page_id, plist in recent.items():
                if not isinstance(plist, list):
                    continue
                page_name = pages_map.get(str(page_id), str(page_id))
                for p in plist:
                    if not isinstance(p, dict):
                        continue
                    fb_count += 1
                    items.append({
                        "date": str(p.get("at") or ""),
                        "topic": str(p.get("topic") or ""),
                        "platform": "Facebook",
                        "url": str(p.get("url") or ""),
                        "page": page_name,
                        "status": "yayinlandi",
                    })

    # YouTube: logs/setenay_youtube_yukleme.json
    yt_count = 0
    yt_note = ""
    yt_data = _read_json_safe(_HERMES_YT_STATE)
    if isinstance(yt_data, dict):
        yt_note = str(yt_data.get("not") or "")
        kanal = str(yt_data.get("kanal") or "")
        yt_mtime = ""
        try:
            yt_mtime = datetime.fromtimestamp(os.path.getmtime(_HERMES_YT_STATE)).strftime("%Y-%m-%d %H:%M")
        except Exception:
            pass
        videolar = yt_data.get("videolar")
        if isinstance(videolar, list):
            for v in videolar:
                if not isinstance(v, dict):
                    continue
                yt_count += 1
                items.append({
                    "date": str(v.get("tarih") or yt_mtime),
                    "topic": str(v.get("baslik") or v.get("dosya") or ""),
                    "platform": "YouTube",
                    "url": str(v.get("youtube_url") or kanal or ""),
                    "page": "@SetenaysCollection",
                    "status": str(v.get("durum") or ""),
                })

    items.sort(key=lambda x: x.get("date") or "", reverse=True)
    return {
        "ok": True,
        "count": len(items),
        "items": items,
        "platforms": {
            "Facebook": {"available": fb_count > 0, "count": fb_count, "note": "" if fb_count else "kayıt yok"},
            "Instagram": {"available": False, "count": 0, "note": "kayıt yok"},
            "Gimapp": {"available": False, "count": 0, "note": "kayıt yok"},
            "YouTube": {"available": yt_count > 0, "count": yt_count, "note": yt_note if yt_count else "kayıt yok"},
        },
    }


def _hermes_takvim_data() -> dict[str, Any]:
    from datetime import timedelta as _td
    now = datetime.now()
    today = now.date()
    pages = _hermes_page_list()
    fb_data = _read_json_safe(_HERMES_SIRALI_STATE)
    blog_data = _read_json_safe(_HERMES_BLOG_STATE)

    next_index = 0
    if isinstance(fb_data, dict) and isinstance(fb_data.get("next_index"), int):
        next_index = fb_data["next_index"]

    pages_map = {p["id"]: p["name"] for p in pages}

    past_by_day: dict[str, list[dict[str, Any]]] = {}
    if isinstance(fb_data, dict) and isinstance(fb_data.get("recent_posts"), dict):
        for page_id, plist in fb_data["recent_posts"].items():
            if not isinstance(plist, list):
                continue
            page_name = pages_map.get(str(page_id), str(page_id))
            for p in plist:
                if not isinstance(p, dict):
                    continue
                at = str(p.get("at") or "")
                day_key = at[:10]
                if len(day_key) == 10:
                    past_by_day.setdefault(day_key, []).append({
                        "time": at[11:16] if len(at) >= 16 else "",
                        "platform": "Facebook",
                        "title": str(p.get("topic") or ""),
                        "page": page_name,
                        "url": str(p.get("url") or ""),
                    })

    if isinstance(blog_data, dict) and isinstance(blog_data.get("posts"), list):
        for p in blog_data["posts"]:
            if not isinstance(p, dict):
                continue
            day_key = str(p.get("date") or "")[:10]
            if len(day_key) == 10:
                past_by_day.setdefault(day_key, []).append({
                    "time": "10:00",
                    "platform": "Blog",
                    "title": str(p.get("title") or ""),
                    "page": str(p.get("category") or "Blog"),
                    "url": "",
                })

    days: list[dict[str, Any]] = []
    fb_offset = 0
    for d_idx in range(5):
        d = today + _td(days=d_idx)
        day_str = d.strftime("%Y-%m-%d")
        gun_adi = _TR_GUNLER[d.weekday()]
        past_list = sorted(past_by_day.get(day_str, []), key=lambda x: x.get("time") or "")
        planned_list: list[dict[str, Any]] = []

        start_hour = (now.hour + 1) if d_idx == 0 else 0
        for h in range(start_hour, 24):
            if pages:
                pg = pages[(next_index + fb_offset) % len(pages)]
                pg_label = pg["name"]
            else:
                pg_label = f"Sayfa #{next_index + fb_offset}"
            planned_list.append({
                "time": f"{h:02d}:00",
                "platform": "Facebook",
                "title": f"Sıralı paylaşım · {pg_label}",
                "page": pg_label,
            })
            fb_offset += 1

        if d.weekday() in (1, 4):
            if d_idx > 0 or now.hour < 10:
                planned_list.append({
                    "time": "10:00",
                    "platform": "Blog",
                    "title": "Setenay Blog Yazısı (Hermes)",
                    "page": "Setenay's Collection",
                })
                planned_list.sort(key=lambda x: x.get("time") or "")

        days.append({
            "date": day_str,
            "label": f"{d.strftime('%d.%m.%Y')} {gun_adi}",
            "is_today": d_idx == 0,
            "past": past_list,
            "planned": planned_list,
        })

    return {
        "ok": True,
        "today": today.strftime("%Y-%m-%d"),
        "next_index": next_index,
        "total_pages": len(pages),
        "cron": [
            {"schedule": "0 * * * *", "label": "Facebook Sıralı Paylaşım (saat başı 1 sayfa)"},
            {"schedule": "0 10 * * 2,5", "label": "Setenay Blog Yazısı (Salı & Cuma 10:00)"},
        ],
        "days": days,
    }


class JRCWebHandler(BaseHTTPRequestHandler):
    server_version = "JRCWeb/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Konsolu kirletmemek için yalnız hataları yazdır
        pass

    def _send_inline_file(self, real_target: str, mime: str, is_download: bool) -> None:
        try:
            file_size = os.path.getsize(real_target)
        except OSError:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "Dosya okunamadı."})
            return
        orig_name = os.path.basename(real_target) or "dosya"
        ascii_name = orig_name.translate(str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU"))
        ascii_name = re.sub(r"[^\x20-\x7e]", "_", ascii_name).replace('"', "_").replace("\\", "_").strip() or "dosya"
        utf8_name = urllib.parse.quote(orig_name, safe="")
        disp_type = "attachment" if is_download else "inline"

        start = 0
        end = file_size - 1
        status = HTTPStatus.OK
        range_hdr = (self.headers.get("Range") or "").strip()
        if range_hdr and file_size > 0 and not is_download:
            m_range = re.match(r"^bytes=(\d*)-(\d*)$", range_hdr)
            if m_range:
                s_str, e_str = m_range.group(1), m_range.group(2)
                if s_str == "" and e_str != "":
                    suffix = int(e_str)
                    start = max(0, file_size - suffix)
                    end = file_size - 1
                    status = HTTPStatus.PARTIAL_CONTENT
                elif s_str != "":
                    start = int(s_str)
                    if e_str != "":
                        end = min(file_size - 1, int(e_str))
                    status = HTTPStatus.PARTIAL_CONTENT
                if start >= file_size or start > end:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self.end_headers()
                    return

        chunk_len = (end - start + 1) if file_size > 0 else 0
        try:
            with open(real_target, "rb") as f:
                if start > 0:
                    f.seek(start)
                data_bytes = f.read(chunk_len)
        except OSError:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "Dosya okunamadı."})
            return

        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Accept-Ranges", "bytes")
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.send_header("Content-Length", str(len(data_bytes)))
        self.send_header(
            "Content-Disposition",
            f"{disp_type}; filename=\"{ascii_name}\"; filename*=UTF-8''{utf8_name}",
        )
        self.send_header("Cache-Control", "private, max-age=5")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(data_bytes)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _check_auth(self, body_token: str | None = None) -> bool:
        expected = ensure_token()
        # DNS rebinding koruması: Host başlığı yalnızca 127.0.0.1 veya localhost olabilir
        host_hdr = (self.headers.get("Host") or "").split(":")[0].strip().lower()
        if host_hdr and host_hdr not in ("127.0.0.1", "localhost"):
            return False

        # Tarayıcıdan gelen cross-origin (CSRF) isteklerini engelle
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin and not (
            origin.startswith("http://127.0.0.1:") or origin.startswith("http://localhost:")
            or origin in ("http://127.0.0.1", "http://localhost")
        ):
            return False

        hdr_tok = (self.headers.get("X-JRC-Token") or "").strip()
        cookie_tok = ""
        if "Cookie" in self.headers:
            c = SimpleCookie()
            try:
                c.load(self.headers["Cookie"])
                if "jrc_token" in c:
                    cookie_tok = c["jrc_token"].value
            except Exception:
                pass
        parsed = urllib.parse.urlparse(self.path)
        qs_tok = urllib.parse.parse_qs(parsed.query).get("token", [""])[0]

        provided = hdr_tok or (body_token or "").strip() or cookie_tok or qs_tok
        if provided:
            return secrets.compare_digest(provided, expected)

        # Servis kalıcı çalıştığı için her API isteğinde geçerli token zorunludur
        return False

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "/index.html":
            tok = ensure_token()
            html = HTML_TEMPLATE.replace("__JRC_TOKEN_JSON__", json.dumps(tok))
            raw = html.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Set-Cookie", f"jrc_token={tok}; HttpOnly; SameSite=Strict; Path=/")
            self.end_headers()
            self.wfile.write(raw)
            return

        if not self._check_auth():
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Yetkisiz istek (geçersiz web_token)."})
            return

        if path == "/api/image":
            qs = urllib.parse.parse_qs(parsed.query)
            raw_img_path = (qs.get("path", [""])[0] or "").strip()
            if raw_img_path.startswith("file://"):
                raw_img_path = urllib.parse.unquote(raw_img_path[7:])
            if raw_img_path.startswith("~/Desktop/"):
                raw_img_path = "/home/efe/Desktop/" + raw_img_path[len("~/Desktop/"):]
            elif raw_img_path.startswith(("artifacts/", "projeler/")):
                raw_img_path = "/home/efe/Desktop/jev/" + raw_img_path
            if not raw_img_path or not raw_img_path.startswith("/"):
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Geçersiz görsel yolu."})
                return

            real_target = os.path.realpath(raw_img_path)
            allowed_reals = [os.path.realpath(r) for r in IMAGE_ALLOWED_ROOTS if r]
            in_allowed = False
            for root_real in allowed_reals:
                try:
                    if os.path.commonpath([real_target, root_real]) == root_real and real_target != root_real:
                        in_allowed = True
                        break
                except ValueError:
                    continue
            if not in_allowed:
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "İzinli kök dizin dışında erişim engellendi."})
                return

            ext = os.path.splitext(real_target)[1].lower()
            mime = IMAGE_MIME_TYPES.get(ext)
            if not mime:
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Yalnızca görsel uzantılarına (png/jpg/jpeg/webp/gif) izin verilir."})
                return

            if not os.path.isfile(real_target):
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Görsel dosyası bulunamadı."})
                return

            try:
                img_bytes = Path(real_target).read_bytes()
            except OSError:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "Görsel okunamadı."})
                return

            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(img_bytes)))
            self.send_header("Cache-Control", "private, max-age=5")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(img_bytes)
            return

        if path == "/api/file":
            qs = urllib.parse.parse_qs(parsed.query)
            raw_file_path = (qs.get("path", [""])[0] or "").strip()
            if raw_file_path.startswith("file://"):
                raw_file_path = urllib.parse.unquote(raw_file_path[7:])
            if raw_file_path.startswith("~/Desktop/"):
                raw_file_path = "/home/efe/Desktop/" + raw_file_path[len("~/Desktop/"):]
            elif raw_file_path.startswith(("artifacts/", "projeler/")):
                raw_file_path = "/home/efe/Desktop/jev/" + raw_file_path
            if not raw_file_path or not raw_file_path.startswith("/"):
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Geçersiz dosya yolu."})
                return

            real_target = os.path.realpath(raw_file_path)
            allowed_reals = [os.path.realpath(r) for r in IMAGE_ALLOWED_ROOTS if r]
            in_allowed = False
            for root_real in allowed_reals:
                try:
                    if os.path.commonpath([real_target, root_real]) == root_real and real_target != root_real:
                        in_allowed = True
                        break
                except ValueError:
                    continue
            if not in_allowed:
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "İzinli kök dizin dışında erişim engellendi."})
                return

            ext = os.path.splitext(real_target)[1].lower()
            base_name = os.path.basename(real_target).lower()
            if ext in BLOCKED_FILE_EXTS or base_name == ".env" or base_name.startswith(".env."):
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Bu dosya türüne güvenlik nedeniyle erişim engellendi."})
                return
            mime = (
                RESULT_FILE_MIME_TYPES.get(ext)
                or IMAGE_MIME_TYPES.get(ext)
                or NOTIF_MIME_TYPES.get(ext)
                or mimetypes.guess_type(real_target)[0]
                or "application/octet-stream"
            )

            if not os.path.isfile(real_target):
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Dosya bulunamadı."})
                return

            is_download = qs.get("download", ["0"])[0] in ("1", "true", "yes")
            self._send_inline_file(real_target, mime, is_download)
            return

        if path == "/api/hermes-blog":
            self._send_json(HTTPStatus.OK, _hermes_blog_data())
            return

        if path == "/api/hermes-sosyal":
            self._send_json(HTTPStatus.OK, _hermes_sosyal_data())
            return

        if path == "/api/hermes-takvim":
            self._send_json(HTTPStatus.OK, _hermes_takvim_data())
            return

        if path == "/api/notifs":
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                limit = int(qs.get("limit", ["100"])[0])
            except ValueError:
                limit = 100
            scope = (qs.get("scope", ["mine"])[0] or "mine").strip().lower()
            if scope not in ("mine", "all"):
                scope = "mine"
            bot_filter = (qs.get("bot", [""])[0] or "").strip()
            self._send_json(HTTPStatus.OK, _list_notifications(limit=limit, scope=scope, bot_filter=bot_filter))
            return

        if path == "/api/notif-file":
            qs = urllib.parse.parse_qs(parsed.query)
            raw_file_path = (qs.get("path", [""])[0] or "").strip()
            if raw_file_path.startswith("file://"):
                raw_file_path = urllib.parse.unquote(raw_file_path[7:])
            if not raw_file_path or not raw_file_path.startswith("/") or "\x00" in raw_file_path:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Geçersiz dosya yolu."})
                return

            real_target = os.path.realpath(raw_file_path)
            gelen_kok = os.path.realpath(ERETNABOT_GELEN_DIR) + os.sep
            if real_target not in _notif_allowed_attachments() and not real_target.startswith(gelen_kok):
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Bu dosya bildirim defterinde kayıtlı değil."})
                return

            if not os.path.isfile(real_target):
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Bildirim dosyası bulunamadı."})
                return

            ext = os.path.splitext(real_target)[1].lower()
            mime = NOTIF_MIME_TYPES.get(ext) or mimetypes.guess_type(real_target)[0] or "application/octet-stream"
            is_download = qs.get("download", ["0"])[0] in ("1", "true", "yes")
            self._send_inline_file(real_target, mime, is_download)
            return

        if path == "/api/fast":
            self._send_json(HTTPStatus.OK, {"ok": True, "fast_mode": jrc_gate.fast_mode()})
            return

        if path == "/api/cron":
            self._send_json(HTTPStatus.OK, jrc_cron.build_cron_schedule())
            return

        if path == "/api/jobs":
            jobs = list_jobs(100)
            pos = _queue_positions()
            for j in jobs:
                if j.get("id") in pos:
                    j["queue_pos"] = pos[j["id"]]
            self._send_json(HTTPStatus.OK, {"ok": True, "ui_ver": 22, "jobs": jobs, "queue_len": len(pos)})
            return

        if path == "/api/tokens":
            qs = urllib.parse.parse_qs(parsed.query)
            force_refresh = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
            veri: dict[str, Any] | None = None
            if force_refresh:
                try:
                    jrc_usage.collect_agy_usage()
                except Exception:
                    pass
                try:
                    jrc_usage.collect_claude_quota()
                except Exception:
                    pass
                try:
                    veri = jrc_tokens.refresh()
                except Exception:
                    veri = None
            if veri is None:
                summary_path = jrc_tokens._summary_file()
                try:
                    veri = json.loads(summary_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    try:
                        veri = jrc_tokens.refresh()
                    except Exception:
                        veri = {"zaman": None}
            veri["yas_dk"] = int((time.time() - veri["zaman"]) // 60) if veri.get("zaman") else None
            veri["ok"] = True
            self._send_json(HTTPStatus.OK, veri)
            return

        if path.startswith("/api/job/"):
            job_id = path.split("/api/job/", 1)[1].strip("/")
            meta = _load_job_meta(job_id)
            if not meta:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"İş bulunamadı: {job_id}"})
                return

            qs = urllib.parse.parse_qs(parsed.query)
            try:
                offset = max(0, int(qs.get("offset", ["0"])[0]))
            except ValueError:
                offset = 0

            log_file = _job_log_path(job_id)
            full_output = ""
            result_output = ""
            result_full = ""
            chunk = ""
            next_offset = offset
            if log_file.exists():
                try:
                    raw_bytes = log_file.read_bytes()
                    raw_str = raw_bytes.decode("utf-8", errors="replace")
                    full_output = strip_ansi(raw_str)
                    is_dry = bool(meta.get("dry_run"))
                    result_full = extract_result_section(raw_str, is_dry)
                    result_output = summarize_result(raw_str, dry_run=is_dry, status=meta.get("status"))
                    chunk_bytes = raw_bytes[offset:]
                    chunk = strip_ansi(chunk_bytes.decode("utf-8", errors="replace"))
                    next_offset = len(raw_bytes)
                except OSError:
                    pass

            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "ui_ver": 22,
                    **meta,
                    "queue_pos": _queue_positions().get(job_id),
                    "output": full_output,
                    "result_output": result_output,
                    "result_full": result_full,
                    "chunk": chunk,
                    "next_offset": next_offset,
                },
            )
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Sayfa bulunamadı."})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path not in ("/api/run", "/api/cancel", "/api/stop", "/api/fast", "/api/upload"):
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Uç nokta bulunamadı."})
            return

        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = 0
        body_limit = MAX_POST_BODY_BYTES if parsed.path == "/api/upload" else 512_000
        if length > body_limit:
            self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": "İstek gövdesi çok büyük."})
            return
        raw_body = self.rfile.read(max(0, length))
        try:
            data = json.loads(raw_body.decode("utf-8") or "{}")
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Geçersiz JSON gövdesi."})
            return
        if not isinstance(data, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "JSON gövdesi nesne (object) olmalıdır."})
            return

        if not self._check_auth(body_token=data.get("token")):
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Yetkisiz istek (geçersiz web_token)."})
            return

        if parsed.path == "/api/upload":
            try:
                blob = base64.b64decode(str(data.get("data") or ""), validate=False)
                info = save_uploaded_file(str(data.get("name") or "dosya.bin"), blob)
            except (ValueError, OSError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "file": info})
            return

        if parsed.path == "/api/fast":
            new_state = jrc_gate.set_fast_mode(bool(data.get("on")))
            self._send_json(HTTPStatus.OK, {"ok": True, "fast_mode": new_state})
            return

        if parsed.path == "/api/cancel":
            ok, msg = cancel_queued(str(data.get("id") or "").strip())
            self._send_json(HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST, {"ok": ok, "message": msg, "error": None if ok else msg})
            _kick_queue()
            return

        if parsed.path == "/api/stop":
            job_id = str(data.get("id") or data.get("job_id") or "").strip()
            if not job_id:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "İş kimliği (id) gerekli."})
                return
            uid_raw = data.get("user_id")
            stop_uid: int | None = None
            if uid_raw is not None and uid_raw != "":
                if isinstance(uid_raw, bool):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Geçersiz user_id."})
                    return
                if isinstance(uid_raw, int):
                    stop_uid = uid_raw
                elif isinstance(uid_raw, str) and uid_raw.strip().isdigit():
                    stop_uid = int(uid_raw.strip())
                else:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Geçersiz user_id."})
                    return
            meta = _load_job_meta(job_id)
            if not meta:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"İş bulunamadı: {job_id}"})
                return
            if stop_uid is not None and stop_uid != 2 and meta.get("user_id") != stop_uid:
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Başka kullanıcının görevini durduramazsınız."})
                return
            ok, msg = stop_job(job_id)
            self._send_json(
                HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST,
                {"ok": ok, "message": msg, "error": None if ok else msg},
            )
            return

        uid_raw = data.get("user_id")
        uid = int(uid_raw) if isinstance(uid_raw, int) or (isinstance(uid_raw, str) and uid_raw.isdigit()) else None
        uname = str(data.get("user_name") or "").strip() or None
        ulogin = str(data.get("user_login") or "").strip() or None
        src = str(data.get("source") or "").strip() or None
        etk = str(data.get("etiket") or "").strip() or None

        ok, payload = enqueue_job(
            task=str(data.get("task") or ""),
            tool=str(data.get("tool") or "auto"),
            dry_run=bool(data.get("dry_run", False)),
            user_id=uid,
            user_name=uname,
            user_login=ulogin,
            source=src,
            etiket=etk,
            attachments=data.get("attachments"),
        )
        self._send_json(HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST, payload)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="jrc web",
        description="JRC Yerel Web Arayüzü (yalnızca 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"Dinlenecek yerel port (varsayılan: {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--worker",
        dest="worker_job_id",
        default=None,
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)

    if args.worker_job_id:
        return run_worker(args.worker_job_id)

    tok = ensure_token()
    WEB_JOBS_DIR.mkdir(parents=True, exist_ok=True)
    with _QUEUE_COND:
        backfill_emir_numbers()
    threading.Thread(target=_dispatcher_loop, name="jrc-queue", daemon=True).start()
    threading.Thread(target=_bridge_loop, name="jrc-odoo-bridge", daemon=True).start()

    try:
        server = ThreadingHTTPServer((HOST, args.port), JRCWebHandler)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            print(
                f"\033[31m✗ Hata: {HOST}:{args.port} portu zaten kullanımda.\033[0m\n"
                f"  Farklı bir portla başlatmak için: jrc web --port {args.port + 1}",
                file=sys.stderr,
            )
        else:
            print(f"\033[31m✗ Sunucu başlatılamadı ({HOST}:{args.port}): {exc}\033[0m", file=sys.stderr)
        return 1

    url = f"http://{HOST}:{args.port}/"
    print(
        f"\033[1m⚡ JRC Web Konsolu aktif\033[0m\n"
        f"  ├─ Adres   : \033[36m{url}\033[0m (yalnızca yerel 127.0.0.1)\n"
        f"  ├─ Token   : \033[2m{TOKEN_FILE} (0600)\033[0m\n"
        f"  └─ Geçmiş  : \033[2m{WEB_JOBS_DIR}\033[0m\n"
        f"\033[2mDurdurmak için Ctrl+C basın.\033[0m",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n\033[2mJRC Web kapatıldı.\033[0m")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
