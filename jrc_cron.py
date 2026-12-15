#!/usr/bin/env python3
"""JRC Cron & Zamanlayıcı Takvimi üreticisi.

crontab -l ve kullanıcı systemd timer'larını okuyup:
- Önümüzdeki 24 saatlik saat-saat yapılacaklar listesi (normal/saatlik/günlük/haftalık işler)
- "Her dk", "Her 5 dk", "Her 10 dk" aralıklarında çalışan işler için 1 saatlik ayrı sekmeler
üretir.
"""

from __future__ import annotations

import datetime as dt
import re
import subprocess
from typing import Any


def _parse_cron_field(field: str, min_val: int, max_val: int, is_dow: bool = False) -> set[int]:
    """Standart 5 alanlı cron alanını (örn. '*/5', '1,3,5', '9-17', '*') tamsayı kümesine çevirir."""
    out: set[int] = set()
    field = field.strip()
    if not field:
        return out
    for part in field.split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            base, step_str = part.split("/", 1)
            try:
                step = max(1, int(step_str))
            except ValueError:
                continue
        else:
            base = part

        if base == "*":
            start, end = min_val, max_val
        elif "-" in base:
            a, b = base.split("-", 1)
            try:
                start, end = int(a), int(b)
            except ValueError:
                continue
        else:
            try:
                val = int(base)
            except ValueError:
                continue
            if is_dow and val == 7:
                val = 0
            if min_val <= val <= max_val:
                out.add(val)
            continue

        for v in range(start, end + 1, step):
            vv = 0 if (is_dow and v == 7) else v
            if min_val <= vv <= max_val:
                out.add(vv)
    return out


def _matches_cron(expr: str, t: dt.datetime) -> bool:
    parts = expr.split()
    if len(parts) != 5:
        return False
    m_f, h_f, dom_f, mon_f, dow_f = parts
    mins = _parse_cron_field(m_f, 0, 59)
    hours = _parse_cron_field(h_f, 0, 23)
    doms = _parse_cron_field(dom_f, 1, 31)
    mons = _parse_cron_field(mon_f, 1, 12)
    dows = _parse_cron_field(dow_f, 0, 6, is_dow=True)

    if t.minute not in mins or t.hour not in hours or t.month not in mons:
        return False

    # Python weekday(): Pazartesi=0..Pazar=6 -> cron dow: Pazar=0, Pazartesi=1..Cumartesi=6
    cron_dow = (t.weekday() + 1) % 7
    dom_any = dom_f.strip() == "*"
    dow_any = dow_f.strip() == "*"
    if dom_any and dow_any:
        return True
    if dom_any:
        return cron_dow in dows
    if dow_any:
        return t.day in doms
    return (t.day in doms) or (cron_dow in dows)


def _classify_frequency(expr: str) -> str:
    """Cron ifadesini '1m', '5m', '10m' veya 'normal' (24 saatlik liste) olarak sınıflandırır."""
    parts = expr.split()
    if len(parts) != 5:
        return "normal"
    m_f = parts[0].strip()
    if m_f == "*" or m_f == "*/1":
        return "1m"
    m_step = re.fullmatch(r"\*/(\d+)", m_f)
    if m_step:
        step = int(m_step.group(1))
        if step == 1:
            return "1m"
        if 2 <= step <= 5:
            return "5m"
        if 6 <= step <= 15:
            return "10m"
    # Virgüllü çok sık dakika listesi kontrolü
    mins = _parse_cron_field(m_f, 0, 59)
    if len(mins) >= 30:
        return "1m"
    if len(mins) >= 12:
        return "5m"
    if len(mins) >= 6:
        return "10m"
    return "normal"


def _humanize_command(cmd: str, comment: str = "") -> str:
    """Cron komutunu ve varsa üstündeki yorumu anlaşılır Türkçe eylem cümlesine çevirir."""
    c = cmd.strip()

    # Bilinen script eşleştirmeleri ("şu olacak, şu paylaşılacak" diliyle)
    if "bekci.py site" in c:
        return "Web siteleri erişilebilirlik kontrolü yapılacak (bekci)"
    if "bekci.py" in c:
        return "Odoo ve sistem servisleri bekçi kontrolü yapılacak"
    if "canli_destek.py" in c:
        return "Canlı destek yeni mesaj kontrolü ve bildirimi yapılacak"
    if "siparis_pdf_bildir.py" in c:
        return "Yeni sipariş PDF bildirimleri kontrol edilip iletilecek"
    if "bayi_hesap.py" in c:
        return "Bayi hesap hareketleri kontrol edilip bildirilecek"
    if "ir_esitle.py" in c:
        return "Odoo irsaliye / kayıt eşitlemesi yapılacak"
    if "depo.py teslim" in c:
        return "Depo teslimat kayıtları işlenecek"
    if "hatirlatma.py" in c:
        return "Zamanı gelen hatırlatmalar gönderilecek"
    if "siteci.py yayinla" in c:
        return "Odoo ürünleri web sitelerine yayınlanacak"
    if "trendyol_siparis.py" in c:
        return "Trendyol son 3 gün siparişleri çekilecek"
    if "trendyol_stok_onay.py kuyruk-gonder" in c:
        return "Bekleyen Trendyol WhatsApp stok onay kuyruğu gönderilecek"
    if "render_bildir.py" in c:
        return "kayserimimar.com/render yeni talep ve mesajları Peribot'a iletilecek"
    if "kayseritaseron_dm.py" in c:
        m = re.search(r"--hesap\s+([a-zA-Z0-9_.-]+)", c)
        hesap = f"@{m.group(1)}" if m else "Instagram"
        return f"{hesap} Instagram yorum → DM taşeron kayıt kontrolü yapılacak"
    if "maas_tahakkuk.py" in c:
        return "Maaş tahakkuk kontrolü ve bildirimi yapılacak"
    if "kur.py" in c:
        return "Güncel döviz kurları çekilip Odoo'ya işlenecek"
    if "jrc_kota_tekrar.py" in c:
        return "Kota nedeniyle yarım kalan JRC emirleri yeniden kuyruğa alınacak"
    if "trend_haber_paylas.py" in c:
        return "Güncel trend haberler taranıp paylaşılacak"
    if "hermes_sirali_paylasim.py" in c:
        return "Hermes 39 sayfa saatlik sıralı paylaşımı yapılacak (1 sayfa)"
    if "sosyalmedya.py gunluk6" in c:
        m = re.search(r"--hesap\s+([a-zA-Z0-9_.-]+)", c)
        hesap = f"@{m.group(1)}" if m else "sosyal medya"
        return f"{hesap} günlük görselli sosyal medya paylaşımı yapılacak"
    if "sosyalmedya.py gunluk" in c:
        return "Hermes günlük sosyal medya paylaşımı yapılacak (FB + IG)"
    if "sosyalmedya.py arastirma" in c:
        return "Gezegen Araştırma günlük istatistik paylaşımı yapılacak (FB + ana sayfa)"
    if "sosyalmedya.py yemek" in c:
        return "Günlük yemek / restoran sosyal medya paylaşımı yapılacak"
    if "sosyalmedya.py kea" in c:
        return "KEA Bilgisayar günlük sosyal medya paylaşımı yapılacak"
    if "sosyalmedya.py takvim" in c:
        return "Sosyal medya takvim paylaşımı yapılacak"
    if "tiktok_yonetici.py paylas" in c:
        return "TikTok @yeniekgelir kuyruktan 1 video paylaşılacak"
    if "tiktok_yonetici.py analiz" in c:
        return "TikTok günlük metrik analizi yapılacak"
    if "temizlik_gunluk_paylas.py" in c:
        return "@temizliksirketleriai günlük paylaşımı yapılacak (Gimapp + IG + FB)"
    if "kayseri_is_ilanlari_bot.py" in c:
        return "Kayseri İş İlanları günlük tarama ve paylaşımı yapılacak (FB + Gimapp)"
    if "hermes_setenay_blog.py" in c:
        return "Setenay's Collection blog yazısı yazılıp paylaşılacak"
    if "seo_trend_yazar.py" in c:
        return "keabilgisayar.com Web & SEO/GEO trend yazısı yazılıp paylaşılacak"
    if "Webler/kayserimimar" in c and "yazar.py" in c:
        return "kayserimimar.com günlük blog yazısı yazılıp paylaşılacak"
    if "Webler/keabilgisayar" in c and "yazar.py" in c:
        return "keabilgisayar.com günlük blog yazısı yazılıp paylaşılacak"
    if "eretnastore.com" in c and "yazar.py" in c:
        return "eretnastore.com günlük blog yazısı yazılıp paylaşılacak"
    if "gunlukrapor.py" in c:
        alicilar = re.findall(r"--alici\s+([a-zA-Z0-9_.-]+)", c)
        kime = ", ".join(alicilar) if alicilar else "yöneticiler"
        return f"Günlük rapor gönderilecek ({kime})"
    if "bayi_bakiye_raporu.py" in c:
        alicilar = re.findall(r"--kime\s+([a-zA-Z0-9_.-]+)", c)
        kanal = "WhatsApp" if "--whatsapp" in c else "bildirim"
        kime = ", ".join(alicilar) if alicilar else "tüm alıcılar"
        return f"Bayi bakiye raporu gönderilecek ({kime} · {kanal})"
    if "gunluk_ozet.py" in c:
        return "Peribot günlük çalışma özeti PDF olarak gönderilecek"
    if "sslci.py" in c:
        m = re.search(r"--grup\s+([a-zA-Z0-9_.-]+)", c)
        grup = m.group(1) if m else "tümü"
        return f"SSL sertifika süre kontrolü yapılacak (grup: {grup})"
    if "geocubot_isler.py" in c:
        return "Geocubot günlük işler raporu çalıştırılacak"
    if "yedek.sh" in c:
        return "Odoo günlük sistem yedeği alınacak"
    if "yonetici_gece.py" in c:
        return "Gece yönetici bakım ve kontrol akışı çalıştırılacak"

    # Yorum varsa onu temizleyip kullan
    if comment:
        clean_comment = re.sub(r"\s*\([^)]*\d{2}\.\d{2}\.\d{4}[^)]*\)\s*", " ", comment).strip(" -—:")
        if clean_comment:
            return clean_comment

    # Son çare: script adını çıkar
    m_py = re.search(r"([a-zA-Z0-9_.-]+\.(?:py|sh))", c)
    if m_py:
        return f"{m_py.group(1)} çalıştırılacak"
    return c[:90]


def _read_crontab_entries() -> list[dict[str, Any]]:
    try:
        proc = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=5)
        if proc.returncode != 0:
            return []
        lines = proc.stdout.splitlines()
    except Exception:
        return []

    entries: list[dict[str, Any]] = []
    last_comment = ""
    for raw in lines:
        s = raw.strip()
        if not s:
            last_comment = ""
            continue
        if s.startswith("#"):
            # Standart crontab şablon yorumlarını yoksay
            low = s.lower()
            if any(k in low for k in ("edit this file", "each task", "to define", "minute (m)", "notice that", "output of the", "for more info", "for example", "m h  dom", "durduruldu", "kapatildi", "kapatıldı")):
                last_comment = ""
            else:
                last_comment = s.lstrip("#").strip()
            continue
        if s.startswith("@"):
            # @reboot vb.
            last_comment = ""
            continue
        if re.match(r"^[A-Z_][A-Z0-9_]*=", s):
            continue

        parts = s.split(None, 5)
        if len(parts) < 6:
            last_comment = ""
            continue
        expr = " ".join(parts[:5])
        cmd = parts[5].strip()
        # Yönlendirmeleri gösterim komutundan kırp
        short_cmd = re.sub(r"\s*>>\s*\S+\s*2>&1\s*$", "", cmd).strip()
        freq = _classify_frequency(expr)
        desc = _humanize_command(cmd, last_comment)
        entries.append({
            "expr": expr,
            "cmd": short_cmd,
            "desc": desc,
            "freq": freq,
            "source": "crontab",
        })
        last_comment = ""
    return entries


def _read_user_systemd_timers(now: dt.datetime, horizon_end: dt.datetime) -> list[dict[str, Any]]:
    """Kullanıcı systemd timer'larından önümüzdeki 24 saatte çalışacak olanları okur."""
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "list-timers", "--all", "--no-pager", "--no-legend"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0:
            return []
    except Exception:
        return []

    timer_descs = {
        "jrc-sabah-temizlik.timer": "Günlük 06:00 çöp/cache ve sistem temizliği yapılacak",
        "gimapp-nobetci-eczane.timer": "Gimapp Kayseri nöbetçi eczaneler güncellenecek",
        "gimapp-sosyal-bot.timer": "Gimapp sosyal bot paylaşım kontrolü yapılacak",
        "gimapp-yabanci-haber.timer": "Gimapp yabancı haber akışı taranıp eklenecek",
        "kaysericimen-haber.timer": "Kayseri Çimen haber akışı güncellenecek",
        "kayserimimar-yeni-proje.timer": "kayserimimar.com yeni proje kontrolü yapılacak",
        "rasathane.timer": "Rasathane sistem izleme kontrolü yapılacak",
    }

    out: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        s = line.strip()
        if not s:
            continue
        # Örnek: Wed 2026-12-09 13:00:00 +03 8min ... unit.timer unit.service
        m = re.match(r"^[A-Za-z]{3}\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\s+\S+\s+.*?(\S+\.timer)\s+", s)
        if not m:
            continue
        ts_str, unit = m.group(1), m.group(2)
        if unit.startswith(("snap.", "launchpadlib")):
            continue
        try:
            next_dt = dt.datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        if not (now <= next_dt <= horizon_end):
            continue
        desc = timer_descs.get(unit, f"Systemd zamanlayıcı çalışacak ({unit.replace('.timer', '')})")
        out.append({
            "time_dt": next_dt,
            "time": next_dt.strftime("%H:%M"),
            "desc": desc,
            "schedule": "systemd-timer",
            "source": "systemd",
            "cmd": unit,
        })
    return out


def build_cron_schedule() -> dict[str, Any]:
    now = dt.datetime.now().replace(second=0, microsecond=0)
    entries = _read_crontab_entries()

    normal_entries = [e for e in entries if e["freq"] == "normal"]
    freq_groups: dict[str, list[dict[str, Any]]] = {
        "1m": [e for e in entries if e["freq"] == "1m"],
        "5m": [e for e in entries if e["freq"] == "5m"],
        "10m": [e for e in entries if e["freq"] == "10m"],
    }

    # 1) 24 saatlik saat-saat liste (normal işler + systemd user timers)
    start_hour = now.replace(minute=0)
    horizon_end = now + dt.timedelta(hours=24)
    systemd_runs = _read_user_systemd_timers(now, horizon_end)

    hours_24: list[dict[str, Any]] = []
    total_24h_runs = 0

    for h_offset in range(24):
        slot_start = start_hour + dt.timedelta(hours=h_offset)
        slot_end = slot_start + dt.timedelta(hours=1)
        items: list[dict[str, Any]] = []

        for minute in range(60):
            t = slot_start + dt.timedelta(minutes=minute)
            if t < now or t >= horizon_end:
                continue
            for e in normal_entries:
                if _matches_cron(e["expr"], t):
                    items.append({
                        "time": t.strftime("%H:%M"),
                        "desc": e["desc"],
                        "schedule": e["expr"],
                        "source": e["source"],
                        "cmd": e["cmd"],
                    })

        for sr in systemd_runs:
            if slot_start <= sr["time_dt"] < slot_end:
                items.append({
                    "time": sr["time"],
                    "desc": sr["desc"],
                    "schedule": sr["schedule"],
                    "source": sr["source"],
                    "cmd": sr["cmd"],
                })

        items.sort(key=lambda x: (x["time"], x["desc"]))
        total_24h_runs += len(items)

        if slot_start.date() == now.date():
            day_label = f"Bugün ({slot_start.strftime('%d.%m')})"
        else:
            day_label = f"Yarın ({slot_start.strftime('%d.%m')})"

        hours_24.append({
            "hour_label": f"{slot_start.strftime('%H:00')} - {slot_end.strftime('%H:00')}",
            "date_label": day_label,
            "is_current": h_offset == 0,
            "count": len(items),
            "items": items,
        })

    # 2) Sık tekrarlanan işler için 1 saatlik ayrı sekmeler (Her dk, 5 dk, 10 dk)
    freq_labels = {
        "1m": "Her dk (1 Saatlik)",
        "5m": "Her 5 dk (1 Saatlik)",
        "10m": "Her 10 dk (1 Saatlik)",
    }
    freq_tabs: dict[str, Any] = {}
    for key in ("1m", "5m", "10m"):
        group_entries = freq_groups[key]
        slots: list[dict[str, Any]] = []
        for m_offset in range(1, 61):
            t = now + dt.timedelta(minutes=m_offset)
            matched: list[dict[str, Any]] = []
            for e in group_entries:
                if _matches_cron(e["expr"], t):
                    matched.append({
                        "desc": e["desc"],
                        "schedule": e["expr"],
                        "cmd": e["cmd"],
                    })
            if matched:
                slots.append({
                    "time": t.strftime("%H:%M"),
                    "count": len(matched),
                    "items": matched,
                })
        freq_tabs[key] = {
            "label": freq_labels[key],
            "jobs": [
                {"desc": e["desc"], "schedule": e["expr"], "cmd": e["cmd"]}
                for e in group_entries
            ],
            "slots": slots,
        }

    return {
        "ok": True,
        "generated_at": now.strftime("%d.%m.%Y %H:%M"),
        "summary": {
            "total_jobs": len(entries),
            "normal_jobs": len(normal_entries),
            "hourly_24h_runs": total_24h_runs,
            "every_1m_jobs": len(freq_groups["1m"]),
            "every_5m_jobs": len(freq_groups["5m"]),
            "every_10m_jobs": len(freq_groups["10m"]),
        },
        "hours_24": hours_24,
        "freq_tabs": freq_tabs,
    }


if __name__ == "__main__":
    import json
    data = build_cron_schedule()
    print(json.dumps(data["summary"], ensure_ascii=False, indent=2))
