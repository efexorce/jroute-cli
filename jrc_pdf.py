#!/home/efe/Desktop/jev/projeler/odoo/.venv/bin/python
# -*- coding: utf-8 -*-
"""JRC / JEV Şablonlu Emir & Markdown PDF Üretici ve Peribot Telegram Göndericisi.

Sıfırdan PDF scripti yazmak yerine; mevcut bir emrin (emirN) çıktısını,
bir Markdown/metin dosyasını veya doğrudan verilen başlık/içeriği saniyeler içinde
DejaVuSans Türkçe font destekli kurumsal A4 (Yatay veya Dikey) PDF raporuna
dönüştürür ve istenirse Peribot üzerinden Telegram'a gönderir.
Görsel ekleme işlemi varsayılan olarak kapalıdır (yalnızca metin/tablo PDF üretilir).

Kullanım Örnekleri:
  1. Geçmiş bir emrin çıktısını otomatik PDF yap (ve istenirse Telegram'dan gönder):
     /home/efe/Desktop/jev/projeler/odoo/.venv/bin/python /home/efe/Desktop/jev/jrc_pdf.py --emir 798
     /home/efe/Desktop/jev/projeler/odoo/.venv/bin/python /home/efe/Desktop/jev/jrc_pdf.py --emir 798 --telegram

  2. Bir Markdown veya metin dosyasını PDF'e dönüştür:
     /home/efe/Desktop/jev/projeler/odoo/.venv/bin/python /home/efe/Desktop/jev/jrc_pdf.py --girdi rapor.md --baslik "Rapor Başlığı" --cikti artifacts/rapor.pdf

  3. Stdin veya doğrudan metin ile PDF üret:
     /home/efe/Desktop/jev/projeler/odoo/.venv/bin/python /home/efe/Desktop/jev/jrc_pdf.py --baslik "Özet" --metin "..." --cikti artifacts/ozet.pdf
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import warnings
from pathlib import Path
from typing import Any

# Pillow yüklü olmayan venv'lerde (ör. jrc_web .venv) fpdf2 import edilirken çıkan
# "Pillow could not be imported - fpdf2 will not be able to add any image" uyarısını sustur.
warnings.filterwarnings("ignore", message=r".*fpdf2 will not be able to add any image.*")

JEV_ROOT = Path(__file__).resolve().parent
ODOO_DIR = JEV_ROOT / "projeler" / "odoo"
ARTIFACTS_DIR = JEV_ROOT / "artifacts"
FONT_DIR = Path("/usr/share/fonts/truetype/dejavu")

try:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        from fpdf import FPDF
except ImportError:
    for _sp in (ODOO_DIR / ".venv" / "lib").glob("python*/site-packages"):
        if str(_sp) not in sys.path:
            sys.path.append(str(_sp))
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            from fpdf import FPDF
    except ImportError:
        FPDF = object  # type: ignore[misc,assignment]

TARGET_CHAT_ID = 900224672
TARGET_USER = "mustafaulker34"
TARGET_BOT = "peribot"

if str(JEV_ROOT) not in sys.path:
    sys.path.insert(0, str(JEV_ROOT))

import jrc_context

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]|\r")
DIRECTOR_BLOCK_RE = re.compile(
    r"🎬 Yönetici \([^)]+\):[^\n]*(?:iş emri|seçilen yürütücü model)[^\n]*"
    r"(?:\n[^\n]*🎬 Yönetici \([^)]+\):[^\n]*)*\n\x1b\[2m[\s\S]*?\x1b\[0m\r?\n*"
)
DIRECTOR_WAIT_RE = re.compile(r"🎬 Yönetici \([^)]+\):[^\n]*iş emri[^\n]*\s*$")
DIRECTOR_FALLBACK_RE = re.compile(r"🎬 Yönetici \([^)]+\):[^\n]*iş emri alınamadı[^\n]*\n*")
ROUTER_CMD_RE = re.compile(r"^\s*└─ Komut\s*:[^\n]*\n*", flags=re.MULTILINE)
POST_DIRECTOR_LINE_RE = re.compile(
    r"^\s*🎬 Yönetici \([^)]+\):\s*(?:sonuç denetleniyor|seçilen yürütücü model|✓ \.jrc_context\.md|kalıcı değişiklik yok|not yazımı|not yazılamadı)"
)
POST_WORKER_LINE_RE = re.compile(r"^\s*(?:✓ Ajan oturumu tamamlandı\.|🧠 Hafıza Notu \()")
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
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((?:file://|https?://|/|conversation://)[^)]+\)")
IMAGE_PATH_RE = re.compile(
    r"(?:^|[\s\"'`(\[<=]|file://)((?:/home/efe/[^\s\"'`<>()\[\]*?]+|artifacts/[^\s\"'`<>()\[\]*?]+|projeler/[^\s\"'`<>()\[\]*?]+)\.(?:png|jpe?g|webp))",
    re.IGNORECASE,
)


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def clean_md_inline(text: str) -> str:
    s = MD_LINK_RE.sub(r"\1", text)
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    s = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"\1", s)
    s = re.sub(r"`([^`]+)`", r"\1", s)
    return s.strip()


def extract_clean_emir_body(raw_text: str) -> tuple[str, str]:
    """Ham emir logundan (1) ajanın nihai yanıt metnini ve (2) tek satırlık sonuç notunu ayıklar."""
    if not raw_text or not raw_text.strip():
        return "", ""

    m_dir = DIRECTOR_BLOCK_RE.search(raw_text)
    if m_dir:
        body = strip_ansi(raw_text[m_dir.end():])
    else:
        clean = strip_ansi(raw_text)
        m_fb = DIRECTOR_FALLBACK_RE.search(clean)
        if m_fb:
            body = clean[m_fb.end():]
        else:
            m_cmd = ROUTER_CMD_RE.search(clean)
            if m_cmd:
                body = clean[m_cmd.end():]
            else:
                body = clean

    kept: list[str] = []
    for ln in body.splitlines():
        if POST_DIRECTOR_LINE_RE.match(ln) or POST_WORKER_LINE_RE.match(ln):
            continue
        if RUNTIME_NOISE_RE.match(ln):
            continue
        if ln.strip().startswith("🎬 Yönetici (") and ("iş emri" in ln or "seçilen yürütücü" in ln):
            continue
        kept.append(ln)

    deduped: list[str] = []
    for i, ln in enumerate(kept):
        s = ln.strip()
        if len(s) >= 12 and s[-1] not in ".!?:)" and i + 1 < len(kept):
            nxt = kept[i + 1].strip()
            if nxt.startswith(s[:16]) and len(nxt) > len(s):
                continue
        deduped.append(ln)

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

    sonuc_notu = ""
    final_lines: list[str] = []
    for ln in filtered:
        if KATEGORI_TAG_LINE_RE.match(ln):
            continue
        m_sonuc = SONUC_TAG_LINE_RE.match(ln)
        if m_sonuc:
            sonuc_notu = m_sonuc.group(1).strip()
            continue
        final_lines.append(ln)

    return "\n".join(final_lines).strip(), sonuc_notu


def discover_related_images(emir_no: int | None, text: str) -> list[Path]:
    """Metin içinde geçen veya artifacts/emirN* klasöründe bulunan görselleri (en fazla 6 adet) bulur."""
    found: list[Path] = []
    seen: set[Path] = set()

    if emir_no is not None:
        for cand_dir in sorted(ARTIFACTS_DIR.glob(f"emir{emir_no}*")):
            if cand_dir.is_dir():
                for sub in [cand_dir / "out", cand_dir]:
                    if sub.is_dir():
                        for img in sorted(sub.glob("*.png")) + sorted(sub.glob("*.jpg")):
                            rp = img.resolve()
                            if rp not in seen and rp.stat().st_size > 1000:
                                seen.add(rp)
                                found.append(rp)

    for m in IMAGE_PATH_RE.finditer(text or ""):
        raw_p = m.group(1).strip()
        p = Path(raw_p) if raw_p.startswith("/") else (JEV_ROOT / raw_p)
        if p.exists() and p.is_file():
            rp = p.resolve()
            if rp not in seen and rp.stat().st_size > 1000:
                seen.add(rp)
                found.append(rp)

    return found[:6]


class JrcTemplatePDF(FPDF):
    """Kurumsal Türkçe DejaVuSans PDF Rapor Şablonu (A4 Yatay / Dikey)."""

    def __init__(
        self,
        title: str,
        subtitle: str = "",
        orientation: str = "L",
        footer_label: str = "JEV / JRC Otomasyon Raporu",
    ) -> None:
        super().__init__(orientation=orientation, unit="mm", format="A4")
        self.report_title = title
        self.report_subtitle = subtitle
        self.footer_label = footer_label
        self.is_landscape = orientation.upper() == "L"
        self.page_w = 297.0 if self.is_landscape else 210.0
        self.page_h = 210.0 if self.is_landscape else 297.0
        self.content_w = self.page_w - 24.0

        self.set_margins(left=12.0, top=26.0, right=12.0)
        self.set_auto_page_break(auto=True, margin=14.0)

        self.add_font("DejaVu", "", str(FONT_DIR / "DejaVuSans.ttf"))
        self.add_font("DejaVu", "B", str(FONT_DIR / "DejaVuSans-Bold.ttf"))
        self.add_font("DejaVu", "I", str(FONT_DIR / "DejaVuSans-Oblique.ttf"))
        self.add_font("DejaVuMono", "", str(FONT_DIR / "DejaVuSansMono.ttf"))
        self.alias_nb_pages()

        c_reg = set(self.fonts["dejavu"].cmap.keys())
        c_bold = set(self.fonts["dejavuB"].cmap.keys())
        c_ital = set(self.fonts["dejavuI"].cmap.keys())
        c_mono = set(self.fonts["dejavumono"].cmap.keys())
        self._allowed = c_reg & c_bold & c_ital
        self._allowed_mono = c_mono

    def safe(self, text: str, mono: bool = False) -> str:
        if not text:
            return ""
        replacements = {
            "\u201c": '"',
            "\u201d": '"',
            "\u2018": "'",
            "\u2019": "'",
            "\u2192": "->",
            "\u2190": "<-",
            "\u2194": "<->",
            "\u2264": "<=",
            "\u2265": ">=",
            "\u2260": "!=",
            "\u2026": "...",
            "\u2013": "-",
            "\u2014": "-",
            "\u00a0": " ",
        }
        allowed_set = self._allowed_mono if mono else self._allowed
        out: list[str] = []
        for ch in str(text):
            if ch in ("\n", "\t", " "):
                out.append("    " if ch == "\t" else ch)
                continue
            if ch in replacements and ord(ch) not in allowed_set:
                out.append(replacements[ch])
                continue
            if ord(ch) in allowed_set:
                out.append(ch)
        res = "".join(out)
        if not mono:
            res = re.sub(r" {2,}", " ", res)
        return res.strip() if not mono else res.rstrip()

    def header(self) -> None:
        if getattr(self, "_full_bleed_slide", False):
            return
        self.set_fill_color(11, 17, 32)
        self.rect(0, 0, self.page_w, 21.0, "F")
        self.set_fill_color(56, 189, 248)
        self.rect(0, 21.0, self.page_w, 1.1, "F")

        self.set_xy(12.0, 4.2)
        self.set_font("DejaVu", "B", 12.2)
        self.set_text_color(248, 250, 252)
        title_txt = self.safe(self.report_title)
        if len(title_txt) > 105:
            title_txt = title_txt[:102].rstrip() + "..."
        self.cell(self.content_w, 6.8, title_txt, new_x="LMARGIN", new_y="NEXT")

        self.set_xy(12.0, 12.0)
        self.set_font("DejaVu", "", 8.2)
        self.set_text_color(148, 163, 184)
        sub_txt = self.safe(self.report_subtitle)
        if len(sub_txt) > 140:
            sub_txt = sub_txt[:137].rstrip() + "..."
        self.cell(self.content_w, 5.0, sub_txt, new_x="LMARGIN", new_y="NEXT")
        self.set_y(25.5)

    def footer(self) -> None:
        if getattr(self, "_full_bleed_slide", False):
            return
        self.set_y(-10.5)
        self.set_draw_color(215, 222, 232)
        self.line(12.0, self.get_y(), self.page_w - 12.0, self.get_y())
        self.ln(1.5)
        self.set_font("DejaVu", "", 7.8)
        self.set_text_color(110, 120, 135)
        self.cell(
            0,
            4.5,
            self.safe(f"{self.footer_label}  |  Sayfa {self.page_no()} / {{nb}}"),
            align="C",
        )

    def draw_kpi_bar(self, items: list[tuple[str, str]]) -> None:
        if not items:
            return
        n = len(items)
        gap = 3.0
        box_w = (self.content_w - gap * (n - 1)) / n
        box_h = 13.5
        y = self.get_y()
        if y + box_h > self.page_h - 16.0:
            self.add_page()
            y = self.get_y()

        for i, (label, val) in enumerate(items):
            bx = 12.0 + i * (box_w + gap)
            self.set_fill_color(241, 245, 249)
            self.set_draw_color(203, 213, 225)
            self.rect(bx, y, box_w, box_h, "DF")
            self.set_fill_color(37, 99, 235)
            self.rect(bx, y, 2.2, box_h, "F")

            self.set_xy(bx + 4.2, y + 1.8)
            self.set_font("DejaVu", "B", 7.4)
            self.set_text_color(100, 116, 139)
            self.cell(box_w - 6.0, 3.8, self.safe(label.upper()))

            self.set_xy(bx + 4.2, y + 6.3)
            self.set_font("DejaVu", "B", 9.0)
            self.set_text_color(15, 23, 42)
            v_str = self.safe(val)
            max_ch = int((box_w - 6.0) / 1.85)
            if len(v_str) > max_ch:
                v_str = v_str[: max(10, max_ch - 2)] + "..."
            self.cell(box_w - 6.0, 4.8, v_str)

        self.set_y(y + box_h + 3.5)

    def draw_summary_box(self, title: str, text: str, accent: tuple[int, int, int] = (14, 165, 233)) -> None:
        clean_title = self.safe(title)
        clean_text = self.safe(text)
        if not clean_text:
            return
        self.set_font("DejaVu", "B", 9.0)
        h_t = self.multi_cell(self.content_w - 10.0, 4.8, clean_title, dry_run=True, output="HEIGHT")
        self.set_font("DejaVu", "", 8.4)
        h_b = self.multi_cell(self.content_w - 10.0, 4.6, clean_text, dry_run=True, output="HEIGHT")
        box_h = h_t + h_b + 6.0

        if self.get_y() + box_h > self.page_h - 15.0:
            self.add_page()

        x = 12.0
        y = self.get_y()
        self.set_fill_color(248, 250, 252)
        self.set_draw_color(203, 213, 225)
        self.rect(x, y, self.content_w, box_h, "DF")
        self.set_fill_color(*accent)
        self.rect(x, y, 3.2, box_h, "F")

        self.set_xy(x + 5.5, y + 2.4)
        self.set_font("DejaVu", "B", 9.0)
        self.set_text_color(15, 23, 42)
        self.multi_cell(self.content_w - 10.0, 4.8, clean_title, new_x="LMARGIN", new_y="NEXT")

        self.set_x(x + 5.5)
        self.set_font("DejaVu", "", 8.4)
        self.set_text_color(51, 65, 85)
        self.multi_cell(self.content_w - 10.0, 4.6, clean_text, new_x="LMARGIN", new_y="NEXT")
        self.set_y(y + box_h + 3.0)

    def draw_section_heading(self, text: str, level: int = 1) -> None:
        clean = self.safe(clean_md_inline(text))
        if not clean:
            return
        if self.get_y() > self.page_h - 26.0:
            self.add_page()
        self.ln(1.5)
        y = self.get_y()
        if level == 1:
            self.set_fill_color(235, 242, 252)
            self.rect(12.0, y, self.content_w, 7.6, "F")
            self.set_fill_color(37, 99, 235)
            self.rect(12.0, y, 2.8, 7.6, "F")
            self.set_xy(17.0, y + 1.3)
            self.set_font("DejaVu", "B", 10.0)
            self.set_text_color(15, 23, 42)
            self.cell(self.content_w - 6.0, 5.0, clean, new_x="LMARGIN", new_y="NEXT")
            self.set_y(y + 9.2)
        else:
            self.set_x(12.0)
            self.set_font("DejaVu", "B", 9.2)
            self.set_text_color(30, 58, 138)
            self.multi_cell(self.content_w, 5.0, clean, new_x="LMARGIN", new_y="NEXT")
            self.ln(0.8)

    def draw_paragraph(self, text: str) -> None:
        clean = self.safe(clean_md_inline(text))
        if not clean:
            return
        if self.get_y() > self.page_h - 18.0:
            self.add_page()
        self.set_x(12.0)
        self.set_font("DejaVu", "", 8.5)
        self.set_text_color(30, 41, 59)
        self.multi_cell(self.content_w, 4.7, clean, new_x="LMARGIN", new_y="NEXT")
        self.ln(1.2)

    def draw_bullet(self, text: str, indent: int = 0) -> None:
        raw_clean = clean_md_inline(text)
        if not raw_clean:
            return
        if self.get_y() > self.page_h - 18.0:
            self.add_page()
        pad = 12.0 + min(indent, 3) * 4.5
        avail_w = self.content_w - (pad - 12.0)
        bullet_sym = "•" if indent == 0 else "-"

        m_kv = re.match(r"^([^:]{2,48}):\s+(.+)$", raw_clean)
        if m_kv and "**" in text:
            k_txt = self.safe(f"{bullet_sym} {m_kv.group(1)}: ")
            v_txt = self.safe(m_kv.group(2))
            self.set_x(pad)
            self.set_font("DejaVu", "B", 8.4)
            self.set_text_color(15, 23, 42)
            self.multi_cell(avail_w, 4.6, f"{k_txt}{v_txt}", new_x="LMARGIN", new_y="NEXT")
        else:
            self.set_x(pad)
            self.set_font("DejaVu", "", 8.4)
            self.set_text_color(30, 41, 59)
            self.multi_cell(avail_w, 4.6, self.safe(f"{bullet_sym} {raw_clean}"), new_x="LMARGIN", new_y="NEXT")
        self.ln(0.7)

    def draw_code_block(self, lines: list[str]) -> None:
        if not lines:
            return
        cleaned_lines = [self.safe(ln, mono=True) for ln in lines[:45]]
        code_txt = "\n".join(cleaned_lines)
        self.set_font("DejaVuMono", "", 7.5)
        h_code = self.multi_cell(self.content_w - 8.0, 4.0, code_txt, dry_run=True, output="HEIGHT")
        box_h = h_code + 4.5
        if self.get_y() + box_h > self.page_h - 15.0:
            self.add_page()
        x = 12.0
        y = self.get_y()
        self.set_fill_color(15, 23, 42)
        self.set_draw_color(51, 65, 85)
        self.rect(x, y, self.content_w, box_h, "DF")
        self.set_xy(x + 4.0, y + 2.2)
        self.set_text_color(226, 232, 240)
        self.multi_cell(self.content_w - 8.0, 4.0, code_txt, new_x="LMARGIN", new_y="NEXT")
        self.set_y(y + box_h + 2.5)

    def draw_table(self, rows: list[list[str]]) -> None:
        if not rows:
            return
        num_cols = max(len(r) for r in rows)
        if num_cols == 0:
            return

        norm_rows: list[list[str]] = []
        for r in rows:
            padded = [self.safe(clean_md_inline(c)) for c in r] + [""] * (num_cols - len(r))
            norm_rows.append(padded[:num_cols])

        # Sütun genişliklerini içerik uzunluğuna göre orantılı dağıt
        col_weights: list[float] = []
        for c_idx in range(num_cols):
            max_len = max((len(r[c_idx]) for r in norm_rows), default=8)
            col_weights.append(max(10.0, min(float(max_len), 65.0)))
        total_weight = sum(col_weights) or 1.0
        col_widths = [(w / total_weight) * self.content_w for w in col_weights]

        def _render_header() -> None:
            self.set_x(12.0)
            self.set_fill_color(20, 30, 52)
            self.set_draw_color(203, 213, 225)
            self.set_text_color(248, 250, 252)
            self.set_font("DejaVu", "B", 8.0)
            hdr = norm_rows[0]
            heights = [
                self.multi_cell(col_widths[i] - 2.0, 4.3, hdr[i] or " ", dry_run=True, output="HEIGHT")
                for i in range(num_cols)
            ]
            row_h = max(heights, default=4.3) + 2.8
            y0 = self.get_y()
            x0 = 12.0
            for i in range(num_cols):
                self.set_fill_color(20, 30, 52)
                self.rect(x0, y0, col_widths[i], row_h, "DF")
                self.set_xy(x0 + 1.2, y0 + 1.4)
                self.multi_cell(col_widths[i] - 2.4, 4.3, hdr[i], new_x="RIGHT", new_y="TOP")
                x0 += col_widths[i]
            self.set_y(y0 + row_h)

        if self.get_y() > self.page_h - 30.0:
            self.add_page()

        _render_header()

        for r_idx, row in enumerate(norm_rows[1:]):
            self.set_font("DejaVu", "", 7.8)
            heights = [
                self.multi_cell(col_widths[i] - 2.4, 4.1, row[i] or " ", dry_run=True, output="HEIGHT")
                for i in range(num_cols)
            ]
            row_h = max(heights, default=4.1) + 2.4
            if self.get_y() + row_h > self.page_h - 15.0:
                self.add_page()
                _render_header()

            y0 = self.get_y()
            x0 = 12.0
            bg = (241, 245, 249) if r_idx % 2 == 0 else (255, 255, 255)
            for i in range(num_cols):
                self.set_fill_color(*bg)
                self.set_draw_color(203, 213, 225)
                self.rect(x0, y0, col_widths[i], row_h, "DF")
                self.set_xy(x0 + 1.2, y0 + 1.2)
                self.set_font("DejaVu", "B" if i == 0 else "", 7.8)
                self.set_text_color(15, 23, 42)
                self.multi_cell(col_widths[i] - 2.4, 4.1, row[i], new_x="RIGHT", new_y="TOP")
                x0 += col_widths[i]
            self.set_y(y0 + row_h)

        self.ln(2.5)

    def render_markdown(self, md_text: str) -> None:
        """Markdown metnini başlık, tablo, kod bloğu, liste ve paragraf olarak PDF'e işler."""
        if not md_text or not md_text.strip():
            self.draw_paragraph("İçerik bulunamadı.")
            return

        lines = md_text.splitlines()
        i = 0
        n = len(lines)

        while i < n:
            ln = lines[i]
            stripped = ln.strip()

            if not stripped or stripped in ("---", "***", "___"):
                i += 1
                continue

            # Kod bloğu (``` ... ```)
            if stripped.startswith("```") or stripped.startswith("~~~"):
                fence = stripped[:3]
                code_buf: list[str] = []
                i += 1
                while i < n and not lines[i].strip().startswith(fence):
                    code_buf.append(lines[i])
                    i += 1
                i += 1
                self.draw_code_block(code_buf)
                continue

            # Markdown Tablosu (| ... |)
            if stripped.startswith("|") and stripped.endswith("|") and stripped.count("|") >= 2:
                table_rows: list[list[str]] = []
                while i < n:
                    s_row = lines[i].strip()
                    if not (s_row.startswith("|") and s_row.endswith("|")):
                        break
                    cells = [c.strip() for c in s_row.strip("|").split("|")]
                    if not all(not c or set(c) <= set("-: ") for c in cells):
                        table_rows.append(cells)
                    i += 1
                if table_rows:
                    self.draw_table(table_rows)
                continue

            # Başlık (#, ##, ### veya **Başlık**)
            m_h = re.match(r"^(#{1,6})\s+(.+)$", stripped)
            if m_h:
                lvl = 1 if len(m_h.group(1)) <= 2 else 2
                self.draw_section_heading(m_h.group(2), level=lvl)
                i += 1
                continue

            m_bh = re.match(r"^\*\*([^*]{3,80})\*\*:?\s*$", stripped)
            if m_bh:
                self.draw_section_heading(m_bh.group(1), level=2)
                i += 1
                continue

            # Madde imi (-, *, •, 1.)
            m_b = re.match(r"^(\s*)(?:[-*•]|\d+[.)])\s+(.+)$", ln)
            if m_b:
                indent_lvl = len(m_b.group(1)) // 2
                self.draw_bullet(m_b.group(2), indent=indent_lvl)
                i += 1
                continue

            # Alıntı (> ...)
            if stripped.startswith(">"):
                q_txt = stripped.lstrip(">").strip()
                self.draw_summary_box("Not / Vurgu", q_txt, accent=(168, 85, 247))
                i += 1
                continue

            # Normal paragraf
            para_lines = [stripped]
            i += 1
            while i < n:
                nxt = lines[i].strip()
                if (
                    not nxt
                    or nxt in ("---", "***", "___")
                    or nxt.startswith(("```", "~~~", "|", "#", ">"))
                    or re.match(r"^(\s*)(?:[-*•]|\d+[.)])\s+", lines[i])
                    or re.match(r"^\*\*([^*]{3,80})\*\*:?\s*$", nxt)
                ):
                    break
                para_lines.append(nxt)
                i += 1
            self.draw_paragraph(" ".join(para_lines))

    def append_image_slides(self, images: list[Path]) -> None:
        """İlgili görselleri/slaytları raporun sonuna tam sayfa olarak ekler."""
        for img_p in images:
            if not img_p.exists():
                continue
            try:
                self._full_bleed_slide = True
                self.add_page()
                self.set_fill_color(11, 17, 32)
                self.rect(0, 0, self.page_w, self.page_h, "F")
                if self.is_landscape:
                    # 16:9 görsel yatay A4 sayfasında ortalanır
                    self.image(str(img_p), x=0, y=21.4, w=297.0)
                else:
                    self.image(str(img_p), x=10.0, y=25.0, w=190.0)
            except Exception:
                pass
            finally:
                self._full_bleed_slide = False


_FAST_PDF_CMD_RE = re.compile(
    r"^\s*emir\s*(\d+)\s+(?:için\s+|hakkında\s+|çıktısını\s+|sonucunu\s+)?"
    r"(?:(?:pdf|pdf'e|pdfe|yap|oluştur|üret|hazırla|raporla|çıkar|çevir|dök|dönüştür|"
    r"at|gönder|bana|olarak|telegram(?:'dan|dan)?|peribot(?:'tan|tan)?|ve)\s*)+[.!?]*\s*$",
    re.IGNORECASE,
)


def parse_fast_emir_pdf_request(task: str) -> tuple[int, bool] | None:
    """Görev yalnızca geçmiş bir emrin (`emirN`) PDF yapılmasını (ve opsiyonel olarak
    Telegram/Peribot üzerinden gönderilmesini) istiyorsa `(emir_no, send_telegram)` döndürür.
    Ör: 'emir778 pdf yap telegramdan at', 'emir783 pdf yap', 'emir798 pdf olarak bana raporla'.
    """
    if not task:
        return None
    clean_task = jrc_context._strip_task_boilerplate(task).strip()
    if len(clean_task) > 120 or "\n" in clean_task or "pdf" not in clean_task.lower():
        return None
    m = _FAST_PDF_CMD_RE.match(clean_task)
    if not m:
        return None
    emir_no = int(m.group(1))
    lower = clean_task.lower()
    has_peribot_rule = "[peribot kuralı:" in task.lower()
    wants_tg = (
        has_peribot_rule
        or "telegram" in lower
        or "peribot" in lower
        or bool(re.search(r"\b(at|gönder)\b", lower))
    )
    return emir_no, wants_tg


def run_fast_emir_pdf_cli(
    target_emir_no: int,
    send_telegram: bool = False,
) -> tuple[int, str, dict[str, Any]]:
    """`odoo/.venv/bin/python jrc_pdf.py --emir N` komutunu alt süreç olarak çalıştırır ve
    JRC arayüzü / kategori hafızası ile tam uyumlu sonuç metnini üretir.
    """
    import subprocess

    venv_py = ODOO_DIR / ".venv" / "bin" / "python"
    py_exe = str(venv_py) if venv_py.exists() else sys.executable
    cmd = [py_exe, str(Path(__file__).resolve()), "--emir", str(target_emir_no), "--json"]
    if send_telegram:
        cmd.append("--telegram")

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        err_msg = (proc.stderr or proc.stdout or "PDF üretimi başarısız oldu.").strip()
        return proc.returncode, f"✗ Hızlı PDF üretimi hatası: {err_msg}", {}

    try:
        info = json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception:
        return 0, proc.stdout.strip(), {}

    pdf_path = info.get("pdf_path", "")
    size_b = info.get("size_bytes", 0)
    pages = info.get("pages", 1)
    cats = list(info.get("categories") or ["jev_jrc"])
    if "jev_jrc" not in cats:
        cats.append("jev_jrc")
    if send_telegram and "peribot" not in cats:
        cats.insert(0, "peribot")
    cats_csv = ", ".join(cats)
    task_desc = info.get("task") or f"emir{target_emir_no}"

    tg_sentence = ""
    tg_short = ""
    if send_telegram:
        if info.get("telegram_ok"):
            mid = info.get("telegram_message_id")
            tg_sentence = f" Üretilen PDF dosyası Peribot (@teleperiBot) üzerinden Telegram'a belge olarak gönderildi (message_id={mid})."
            tg_short = f" ve Peribot ile Telegram'a gönderildi (message_id={mid})"
        else:
            tg_err = info.get("telegram_error")
            tg_sentence = f" Telegram gönderimi sırasında hata oluştu: {tg_err}."
            tg_short = " (Telegram gönderim hatası)"

    summary_text = (
        f"emir{target_emir_no} ({task_desc}) çıktısı sıfır bulut LLM token maliyetiyle doğrudan şablonlu "
        f"jrc_pdf.py aracı kullanılarak yatay A4 formatında {pdf_path} ({size_b:,} bayt, {pages} sayfa) "
        f"dosyasına dönüştürüldü.{tg_sentence}\n\n"
        f"[KATEGORI: {cats_csv}]\n"
        f"[SONUC_NOTU: emir{target_emir_no} çıktısı jrc_pdf.py şablonlu PDF aracıyla sıfır token maliyetiyle "
        f"{pdf_path} ({size_b} bayt, {pages} sayfa) olarak üretildi{tg_short}.]"
    )
    return 0, summary_text, info


def slugify_tr(text: str, max_len: int = 36) -> str:
    tr_map = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")
    s = (text or "").translate(tr_map).lower()
    s = re.sub(r"\bemir\s*\d+\b", "", s)
    s = re.sub(r"\b(?:pdf|yap|olustur|uret|raporla|telegramdan|telegram|at|gonder|bana|olarak)\b", "", s)
    s = re.sub(r"[^a-z0-9]+", "_", s).strip("_")
    return s[:max_len].strip("_") or "rapor"


def wait_if_emir_running(emir_no: int, wait_s: float = 12.0) -> tuple[dict[str, Any] | None, Path | None]:
    """Hedef emir halen çalışıyorsa veya yeni bitiyorsa kısa süre tamamlanmasını bekler."""
    deadline = time.time() + max(0.0, wait_s)
    meta, log_path = jrc_context.find_emir_by_no(emir_no)
    while meta and meta.get("status") in ("running", "queued") and time.time() < deadline:
        time.sleep(0.5)
        meta, log_path = jrc_context.find_emir_by_no(emir_no)
    return meta, log_path


def build_pdf_for_emir(
    emir_no: int,
    out_path: Path | None = None,
    orientation: str = "L",
    custom_title: str | None = None,
    extra_markdown: str | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Belirtilen emirN kaydının görev, sonuç notu, kategori hafızası ve çıktı gövdesinden PDF üretir."""
    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    meta, log_path = wait_if_emir_running(emir_no, wait_s=8.0)
    cat_line = jrc_context.find_category_memory_line_for_emir(emir_no)

    raw_task = ""
    status = "done"
    created_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    finished_at = ""
    categories: list[str] = []
    result_note = ""

    if meta:
        raw_task = jrc_context._strip_task_boilerplate(str(meta.get("task") or "")).strip()
        status = str(meta.get("status") or "done")
        created_at = str(meta.get("created_at") or created_at)
        finished_at = str(meta.get("finished_at") or "")
        categories = list(meta.get("categories") or [])
        result_note = str(meta.get("result_note") or "").strip()

    if not categories and raw_task:
        categories = jrc_context.classify_task_categories(raw_task, inherit_refs=True)

    raw_log = ""
    if log_path and log_path.exists():
        try:
            raw_log = log_path.read_bytes().decode("utf-8", errors="replace")
        except OSError:
            raw_log = ""

    body_md, parsed_sonuc = extract_clean_emir_body(raw_log)
    if not result_note and parsed_sonuc:
        result_note = parsed_sonuc
    if not result_note and cat_line and "→ Sonuç:" in cat_line:
        result_note = cat_line.split("→ Sonuç:", 1)[1].strip()
    if not raw_task and cat_line:
        m_ct = re.search(r"\]:\s*(.+?)\s*→ Sonuç:", cat_line)
        if m_ct:
            raw_task = m_ct.group(1).strip()

    if extra_markdown:
        body_md = f"{body_md}\n\n{extra_markdown}".strip() if body_md else extra_markdown.strip()

    if not body_md and result_note:
        body_md = result_note

    if out_path is None:
        slug = slugify_tr(raw_task or f"emir{emir_no}")
        out_path = ARTIFACTS_DIR / f"emir{emir_no}_{slug}_raporu.pdf"
    else:
        out_path = Path(out_path).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)

    short_task = " ".join((raw_task or f"emir{emir_no}").split())
    if len(short_task) > 78:
        short_task = short_task[:75].rstrip() + "..."
    title = custom_title or f"JEV / JRC — emir{emir_no} Raporu: {short_task}"

    cats_str = ", ".join(categories) if categories else "jev_jrc"
    date_str = dt.datetime.now().strftime("%d.%m.%Y %H:%M")
    subtitle = f"Tarih: {date_str}  |  Emir No: emir{emir_no}  |  Kategori: {cats_str}  |  Durum: {status.upper()}"

    pdf = JrcTemplatePDF(
        title=title,
        subtitle=subtitle,
        orientation=orientation,
        footer_label=f"JEV / JRC Otomasyon Raporu — emir{emir_no}",
    )
    pdf.add_page()

    # Süre hesapla
    dur_str = "-"
    if meta and meta.get("started_at") and meta.get("finished_at"):
        try:
            t1 = dt.datetime.strptime(str(meta["started_at"]), "%Y-%m-%d %H:%M:%S")
            t2 = dt.datetime.strptime(str(meta["finished_at"]), "%Y-%m-%d %H:%M:%S")
            dur_s = max(0, int((t2 - t1).total_seconds()))
            dur_str = f"{dur_s} sn" if dur_s < 120 else f"{dur_s // 60} dk {dur_s % 60} sn"
        except ValueError:
            pass

    model_str = "gemini-4-argon-medium"
    if meta and isinstance(meta.get("decision"), dict):
        model_str = str(meta["decision"].get("model") or model_str)

    pdf.draw_kpi_bar(
        [
            ("Emir Numarası", f"emir{emir_no}"),
            ("Kategoriler", cats_str),
            ("Yürütücü Model", model_str),
            ("Başlangıç / Süre", f"{created_at[-8:]} ({dur_str})"),
        ]
    )

    if raw_task:
        pdf.draw_summary_box(f"Emir Tanımı (emir{emir_no})", raw_task, accent=(56, 189, 248))

    if result_note and result_note.lower() not in (body_md[:200].lower() if body_md else ""):
        pdf.draw_summary_box("Kategori Hafızası Sonuç Özeti", result_note, accent=(16, 185, 129))

    pdf.draw_section_heading("Detaylı İşlem Sonucu ve Bulgular", level=1)
    pdf.render_markdown(body_md or "Bu emir için kayıtlı çıktı metni bulunamadı.")

    pdf.output(str(out_path))
    info = {
        "ok": True,
        "emir_no": emir_no,
        "pdf_path": str(out_path),
        "size_bytes": out_path.stat().st_size,
        "pages": pdf.page_no(),
        "categories": categories or ["jev_jrc"],
        "task": raw_task,
        "result_note": result_note,
        "images_count": 0,
    }
    return out_path, info


def build_pdf_from_markdown(
    md_text: str,
    title: str,
    out_path: Path,
    subtitle: str = "",
    orientation: str = "L",
    summary_box: str = "",
    images: list[Path] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Doğrudan verilen Markdown/metin içeriğinden kurumsal şablonlu PDF üretir."""
    out_path = Path(out_path).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if not subtitle:
        subtitle = f"Tarih: {dt.datetime.now().strftime('%d.%m.%Y %H:%M')}  |  JEV / JRC Şablonlu Rapor Üretici"

    pdf = JrcTemplatePDF(
        title=title,
        subtitle=subtitle,
        orientation=orientation,
        footer_label="JEV / JRC Otomasyon Raporu",
    )
    pdf.add_page()
    if summary_box:
        pdf.draw_summary_box("Yönetici Özeti", summary_box, accent=(56, 189, 248))
    pdf.render_markdown(md_text)

    if images:
        pdf.append_image_slides(images)

    pdf.output(str(out_path))
    info = {
        "ok": True,
        "pdf_path": str(out_path),
        "size_bytes": out_path.stat().st_size,
        "pages": pdf.page_no(),
        "images_count": len(images) if images else 0,
    }
    return out_path, info


def send_pdf_via_telegram(
    pdf_path: Path,
    caption: str,
    bot: str = TARGET_BOT,
    chat_id: int = TARGET_CHAT_ID,
    user: str = TARGET_USER,
) -> dict[str, Any]:
    """Üretilen PDF dosyasını `projeler/odoo/telegram_yanit.py` ile Peribot üzerinden gönderir."""
    if str(ODOO_DIR) not in sys.path:
        sys.path.insert(0, str(ODOO_DIR))
    from telegram_yanit import belge_gonder, cevap_kaydet  # type: ignore[import-not-found]

    resp = belge_gonder(chat_id, str(pdf_path), caption, bot=bot)
    cevap_kaydet(bot, user, caption, str(pdf_path))
    return resp


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="JRC / JEV Şablonlu PDF Rapor Üretici ve Peribot Telegram Göndericisi."
    )
    parser.add_argument("--emir", type=int, default=None, help="PDF'e dönüştürülecek emir numarası (ör: 798)")
    parser.add_argument("--girdi", default=None, help="Girdi Markdown veya metin dosyası yolu")
    parser.add_argument("--metin", default=None, help="Doğrudan PDF'e yazılacak Markdown/metin içeriği")
    parser.add_argument("--baslik", default=None, help="PDF rapor başlığı")
    parser.add_argument("--alt-baslik", default="", help="PDF rapor alt başlığı")
    parser.add_argument("--ozet", default="", help="Üst bilgi/özet kutusu metni")
    parser.add_argument("--cikti", default=None, help="Çıktı PDF dosya yolu (varsayılan: artifacts/...)")
    parser.add_argument(
        "--yon",
        choices=["L", "P", "yatay", "dikey"],
        default="L",
        help="Sayfa yönü: L/yatay (varsayılan) veya P/dikey",
    )
    parser.add_argument(
        "--telegram",
        action="store_true",
        help="Üretilen PDF'i Peribot (@teleperiBot) üzerinden Telegram'a gönder",
    )
    parser.add_argument("--bot", default=TARGET_BOT, help="Telegram bot adı (varsayılan: peribot)")
    parser.add_argument("--aciklama", default=None, help="Telegram belge açıklaması (caption)")
    parser.add_argument("--json", action="store_true", help="Çıktıyı JSON olarak yazdır")

    args = parser.parse_args(argv)
    orient = "P" if args.yon in ("P", "dikey") else "L"
    out_p = Path(args.cikti).resolve() if args.cikti else None

    if args.emir is not None:
        pdf_path, info = build_pdf_for_emir(
            emir_no=args.emir,
            out_path=out_p,
            orientation=orient,
            custom_title=args.baslik,
            extra_markdown=args.metin,
        )
    else:
        md_content = args.metin or ""
        if args.girdi:
            g_path = Path(args.girdi).resolve()
            if not g_path.exists():
                print(f"HATA: Girdi dosyası bulunamadı: {g_path}", file=sys.stderr)
                return 2
            md_content = g_path.read_text(encoding="utf-8", errors="replace")
        elif not md_content and not sys.stdin.isatty():
            md_content = sys.stdin.read()

        if not md_content.strip():
            print("HATA: --emir, --girdi, --metin veya stdin üzerinden içerik verilmelidir.", file=sys.stderr)
            return 2

        title = args.baslik or "JEV / JRC Otomasyon Raporu"
        if out_p is None:
            ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
            slug = slugify_tr(title)
            out_p = ARTIFACTS_DIR / f"{slug}_{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"

        pdf_path, info = build_pdf_from_markdown(
            md_text=md_content,
            title=title,
            out_path=out_p,
            subtitle=args.alt_baslik,
            orientation=orient,
            summary_box=args.ozet,
        )

    tg_resp: dict[str, Any] | None = None
    if args.telegram:
        if args.aciklama:
            caption = args.aciklama
        elif args.emir is not None:
            t_preview = (info.get("task") or f"emir{args.emir}")[:70]
            caption = f"📄 emir{args.emir} PDF Raporu — {t_preview} ({info['pages']} sayfa)"
        else:
            caption = f"📄 {args.baslik or pdf_path.name} ({info['pages']} sayfa)"
        try:
            tg_resp = send_pdf_via_telegram(pdf_path, caption=caption, bot=args.bot)
            info["telegram_ok"] = bool(tg_resp.get("ok"))
            info["telegram_message_id"] = (tg_resp.get("result") or {}).get("message_id")
        except Exception as exc:
            info["telegram_ok"] = False
            info["telegram_error"] = str(exc)

    if args.json:
        print(json.dumps(info, ensure_ascii=False))
    else:
        tg_note = ""
        if args.telegram:
            if info.get("telegram_ok"):
                tg_note = f" | Telegram (@{args.bot}) message_id={info.get('telegram_message_id')}"
            else:
                tg_note = f" | Telegram HATASI: {info.get('telegram_error')}"
        print(
            f"✓ PDF Raporu Üretildi: {pdf_path} ({info['size_bytes']} bayt, {info['pages']} sayfa){tg_note}",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
