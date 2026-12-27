import io
import os
import re
import json
import zipfile
import requests
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, List

KST = timezone(timedelta(hours=9))
DART_API_BASE = "https://opendart.fss.or.kr/api"
NAVER_M_BASE = "https://m.stock.naver.com/api/stock"


def parse_num(raw: Any) -> float | None:
    try:
        if raw is None:
            return None
        s = re.sub(r"[^0-9.\-]", "", str(raw))
        return float(s) if s not in ("", "-", ".") else None
    except Exception:
        return None


def load_corp_map(api_key: str, cache_dir: str = "data/state") -> Dict[str, str]:
    if not api_key:
        return {}
    os.makedirs(cache_dir, exist_ok=True)
    today_str = datetime.now(KST).strftime("%Y%m%d")
    cache_path = os.path.join(cache_dir, f"corp_code_{today_str}.json")
    if os.path.exists(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and len(data) > 1000:
                return data
        except Exception:
            pass

    res = requests.get(f"{DART_API_BASE}/corpCode.xml", params={"crtfc_key": api_key}, timeout=25)
    res.raise_for_status()
    if res.content[:2] != b"PK":
        raise RuntimeError(f"OpenDART corpCode.xml 수신 실패: {res.text[:200]}")

    with zipfile.ZipFile(io.BytesIO(res.content)) as zf:
        root = ET.fromstring(zf.read("CORPCODE.xml"))
    mapping = {
        (x.findtext("stock_code") or "").strip(): (x.findtext("corp_code") or "").strip()
        for x in root.findall("list")
        if len((x.findtext("stock_code") or "").strip()) == 6
    }
    with open(cache_path, "w", encoding="utf-8") as f:
        json.dump(mapping, f, ensure_ascii=False)
    return mapping


def fetch_kr_realtime(stock_code: str) -> Dict[str, Any]:
    out = {
        "price": None,
        "chg_1d_pct": None,
        "per": None,
        "pbr": None,
        "div_yield_pct": None,
        "roe_pct": None,
        "opm_pct": None,
        "debt_ratio_pct": None,
        "payout_ratio_pct": None,
    }
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        basic = requests.get(f"{NAVER_M_BASE}/{stock_code}/basic", headers=headers, timeout=8).json()
        out["price"] = parse_num(basic.get("closePrice"))
        out["chg_1d_pct"] = parse_num(basic.get("fluctuationsRatio"))
    except Exception:
        pass

    dps_fallback = None
    try:
        integ = requests.get(f"{NAVER_M_BASE}/{stock_code}/integration", headers=headers, timeout=8).json()
        for item in (integ.get("totalInfos") or []):
            key = item.get("code") or item.get("key") or ""
            val = parse_num(item.get("value"))
            if key == "per" and val and 0 < val < 300:
                out["per"] = round(val, 2)
            elif key == "pbr" and val and 0 < val < 50:
                out["pbr"] = round(val, 2)
            elif key in ("dividendYieldRatio", "dvr") and val is not None and 0 <= val <= 25:
                out["div_yield_pct"] = round(val, 2)
            elif key == "dividend" and val is not None and val > 0:
                dps_fallback = val
    except Exception:
        pass

    if out["div_yield_pct"] is None and dps_fallback and out["price"] and out["price"] > 0:
        calc_dy = round((dps_fallback / out["price"]) * 100, 2)
        if 0 <= calc_dy <= 25:
            out["div_yield_pct"] = calc_dy
    return out


def fetch_dart_recent(api_key: str, corp_code: str, days: int = 7) -> List[Dict[str, Any]]:
    if not api_key or not corp_code:
        return []
    now = datetime.now(KST)
    bgn_de = (now - timedelta(days=days)).strftime("%Y%m%d")
    end_de = now.strftime("%Y%m%d")
    try:
        res = requests.get(
            f"{DART_API_BASE}/list.json",
            params={
                "crtfc_key": api_key,
                "corp_code": corp_code,
                "bgn_de": bgn_de,
                "end_de": end_de,
                "page_no": 1,
                "page_count": 30,
            },
            timeout=10,
        ).json()
        if res.get("status") != "000":
            return []
        return [
            {
                "rcept_no": (d.get("rcept_no") or "").strip(),
                "rcept_dt": (d.get("rcept_dt") or "").strip(),
                "report_nm": (d.get("report_nm") or "").strip(),
                "url": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={(d.get('rcept_no') or '').strip()}",
            }
            for d in (res.get("list") or [])
        ]
    except Exception:
        return []
