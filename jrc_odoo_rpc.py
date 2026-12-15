#!/usr/bin/env python3
"""
JRC Odoo XML-RPC CLI Yardimcisi (sifir harici bagimlilik, yalnizca Python stdlib).

Sandbox icinde ~/.odoo_creds.json (0600) veya ODOO_* ortam degiskenlerinden
yalnizca 4 Odoo baglanti bilgisini okur ve JSON cikti uretir.

Kullanim:
    odoo_rpc <model> <method> ['<json args>'] ['<json kwargs>']

Ornekler:
    odoo_rpc res.users search_read '[[]]' '{"fields":["login"],"limit":1}'
    odoo_rpc res.partner search_read '[[["name","ilike","Mustafa"]]]' '{"fields":["id","name","vat"],"limit":20}'
"""

from __future__ import annotations

import json
import os
import socket
import sys
import xmlrpc.client
from pathlib import Path
from typing import Any

ODOO_KEYS: tuple[str, ...] = ("ODOO_URL", "ODOO_DB", "ODOO_KULLANICI", "ODOO_SIFRE")
DEFAULT_ENV_PATH = Path("/home/efe/Desktop/jev/projeler/odoo/.env")
FALLBACK_LOCAL_URL = "http://127.0.0.1:8069"
RPC_TIMEOUT_SECONDS = 45.0


def parse_odoo_env(env_path: Path) -> dict[str, str]:
    """Verilen .env dosyasindan YALNIZCA 4 ODOO_* degiskenini okur (diger sirlara dokunmaz)."""
    creds: dict[str, str] = {}
    if not env_path.is_file():
        return creds
    try:
        lines = env_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return creds

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if key not in ODOO_KEYS:
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        if val:
            creds[key] = val
    return creds


def load_odoo_credentials(env_path: Path | None = None) -> dict[str, str]:
    """Sirayla ~/.odoo_creds.json, ODOO_* ortam degiskenleri ve (varsa) .env'den 4 anahtari yukler."""
    creds: dict[str, str] = {}

    creds_file_env = os.environ.get("ODOO_CREDS_FILE")
    creds_file = Path(creds_file_env) if creds_file_env else (Path.home() / ".odoo_creds.json")
    if creds_file.is_file():
        try:
            data = json.loads(creds_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k in ODOO_KEYS:
                    v = data.get(k)
                    if isinstance(v, str) and v.strip():
                        creds[k] = v.strip()
        except (OSError, ValueError):
            pass

    for k in ODOO_KEYS:
        if k not in creds:
            v = os.environ.get(k, "").strip()
            if v:
                creds[k] = v

    if len(creds) < len(ODOO_KEYS):
        target_env = env_path or Path(os.environ.get("ODOO_ENV_FILE") or str(DEFAULT_ENV_PATH))
        file_creds = parse_odoo_env(target_env)
        for k in ODOO_KEYS:
            if k not in creds and k in file_creds:
                creds[k] = file_creds[k]

    missing = [k for k in ODOO_KEYS if not creds.get(k)]
    if missing:
        raise RuntimeError(f"Odoo baglanti bilgileri eksik: {', '.join(missing)}")
    return creds


def _scrub(text: str, secrets_to_hide: list[str]) -> str:
    out = text
    for s in secrets_to_hide:
        if s and len(s) >= 3:
            out = out.replace(s, "***")
    return out


def execute_rpc(model: str, method: str, args: list[Any], kwargs: dict[str, Any]) -> Any:
    creds = load_odoo_credentials()
    primary_url = creds["ODOO_URL"].rstrip("/")
    db = creds["ODOO_DB"]
    user = creds["ODOO_KULLANICI"]
    password = creds["ODOO_SIFRE"]

    candidate_urls = [primary_url]
    if primary_url != FALLBACK_LOCAL_URL:
        candidate_urls.append(FALLBACK_LOCAL_URL)

    socket.setdefaulttimeout(RPC_TIMEOUT_SECONDS)
    last_net_err: Exception | None = None

    for base_url in candidate_urls:
        try:
            common = xmlrpc.client.ServerProxy(f"{base_url}/xmlrpc/2/common", allow_none=True)
            uid = common.authenticate(db, user, password, {})
            if not uid:
                raise RuntimeError("Odoo kimlik dogrulamasi basarisiz (uid alinamadi).")
            models = xmlrpc.client.ServerProxy(f"{base_url}/xmlrpc/2/object", allow_none=True)
            return models.execute_kw(db, uid, password, model, method, args, kwargs)
        except xmlrpc.client.Fault as exc:
            msg = _scrub(f"Odoo Fault ({exc.faultCode}): {exc.faultString}", [password, user])
            raise RuntimeError(msg) from None
        except OSError as exc:
            last_net_err = exc
            continue
        except Exception as exc:
            msg = _scrub(str(exc), [password, user])
            raise RuntimeError(msg) from None

    err_txt = _scrub(str(last_net_err or "Baglanti kurulamadi"), [password, user])
    raise RuntimeError(f"Odoo sunucusuna ulasilamadi: {err_txt}")


def _print_help() -> None:
    msg = (
        "Kullanim: odoo_rpc <model> <method> ['<json args>'] ['<json kwargs>']\n"
        "Ornekler:\n"
        "  odoo_rpc res.users search_read '[[]]' '{\"fields\":[\"login\"],\"limit\":1}'\n"
        "  odoo_rpc res.partner search_read '[[[\"name\",\"ilike\",\"Mustafa\"]]]' "
        "'{\"fields\":[\"id\",\"name\",\"vat\"],\"limit\":20}'\n"
        "  odoo_rpc sale.order search_count '[[[\"state\",\"=\",\"sale\"]]]'\n"
    )
    sys.stdout.write(msg)


def main(argv: list[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if not raw_args or raw_args[0] in ("-h", "--help"):
        _print_help()
        return 0 if raw_args else 2

    if len(raw_args) < 2 or len(raw_args) > 4:
        sys.stderr.write(
            json.dumps(
                {
                    "ok": False,
                    "error": "Kullanim: odoo_rpc <model> <method> ['<json args>'] ['<json kwargs>']",
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        return 2

    model = raw_args[0].strip()
    method = raw_args[1].strip()
    if not model or not method:
        sys.stderr.write(json.dumps({"ok": False, "error": "model ve method bos olamaz."}, ensure_ascii=False) + "\n")
        return 2

    try:
        rpc_args: Any = json.loads(raw_args[2]) if len(raw_args) >= 3 and raw_args[2].strip() else []
    except ValueError as exc:
        sys.stderr.write(
            json.dumps({"ok": False, "error": f"Gecersiz JSON args: {exc}"}, ensure_ascii=False) + "\n"
        )
        return 2

    if not isinstance(rpc_args, list):
        sys.stderr.write(
            json.dumps(
                {"ok": False, "error": "JSON args bir dizi (list) olmali, orn: '[[]]' veya '[[[\"id\",\"=\",1]]]'"},
                ensure_ascii=False,
            )
            + "\n"
        )
        return 2

    try:
        rpc_kwargs: Any = json.loads(raw_args[3]) if len(raw_args) >= 4 and raw_args[3].strip() else {}
    except ValueError as exc:
        sys.stderr.write(
            json.dumps({"ok": False, "error": f"Gecersiz JSON kwargs: {exc}"}, ensure_ascii=False) + "\n"
        )
        return 2

    if not isinstance(rpc_kwargs, dict):
        sys.stderr.write(
            json.dumps({"ok": False, "error": "JSON kwargs bir nesne (dict) olmali, orn: '{\"limit\":5}'"}, ensure_ascii=False)
            + "\n"
        )
        return 2

    try:
        result = execute_rpc(model, method, rpc_args, rpc_kwargs)
    except Exception as exc:
        sys.stderr.write(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False) + "\n")
        return 1

    sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2, default=str) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
