#!/usr/bin/env python3
import argparse
import html
import io
import json
import os
import re
import smtplib
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any, Dict, List, Optional, Tuple

import requests

from scoring_engine import classify_cluster_promotion, score_stock_30

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(ROOT_DIR, "config", "rules.json")
ANNUAL_PATH = os.path.join(ROOT_DIR, "data", "annual", "conglomerates_2026.json")
STATE_DIR = os.path.join(ROOT_DIR, "data", "state")
STATE_PATH = os.path.join(STATE_DIR, "cluster_state.json")
CACHE_DIR = os.path.join(ROOT_DIR, "cache")
REPORT_DIR = os.path.join(ROOT_DIR, "reports")

os.makedirs(STATE_DIR, exist_ok=True)
os.makedirs(CACHE_DIR, exist_ok=True)
os.makedirs(REPORT_DIR, exist_ok=True)

DART_API_KEY = os.environ.get("DART_API_KEY", "").strip()
NAVER_EMAIL = os.environ.get("NAVER_EMAIL", "pakjuny@naver.com").strip()
NAVER_APP_PASS = os.environ.get("NAVER_APP_PASS", "").strip()
RECEIVER_EMAIL = os.environ.get("RECEIVER_EMAIL", NAVER_EMAIL).strip()

DART_API_BASE = "https://opendart.fss.or.kr/api"
DART_VIEW_BASE = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo="
NAVER_M_BASE = "https://m.stock.naver.com/api/stock"
NAVER_PC_BASE = "https://finance.naver.com/item/main.naver?code="

KST = timezone(timedelta(hours=9))
NOW_DT = datetime.now(KST)
TODAY_STR = NOW_DT.strftime("%Y%m%d")
TODAY_DASH = NOW_DT.strftime("%Y-%m-%d")
NOW_KST = NOW_DT.strftime("%Y-%m-%d %H:%M:%S KST")

TIER_LABELS = {
    1: "1군 (1~10위)",
    2: "2군 (11~30위)",
    3: "3군 (31~60위)",
    4: "4군 (61~80위)",
    5: "5군 (81~102위)",
}

FALLBACK_GROUPS = {
    "samsung": {
        "group_name": "삼성",
        "rank": 1,
        "listed_companies": [{"ticker": "005930", "name": "삼성전자"}],
    },
    "sk": {
        "group_name": "SK",
        "rank": 2,
        "listed_companies": [{"ticker": "034730", "name": "SK"}],
    },
}

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Mozilla/5.0 (compatible; KRGovernanceTracker/3.0)"})


def load_json(path: str, default: Any = None) -> Any:
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return {} if default is None else default


def save_json(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def resolve_initial_tier(group_obj: Dict[str, Any], rules: Dict[str, Any]) -> int:
    rank = group_obj.get("rank")
    if rank is not None:
        try:
            r = int(rank)
        except (ValueError, TypeError):
            return int(group_obj.get("initial_tier", 3))
        for tier_str, cfg in rules.get("clusters", {}).items():
            if int(cfg.get("rank_min", 999)) <= r <= int(cfg.get("rank_max", -1)):
                return int(tier_str)
        if r <= 10:
            return 1
        if r <= 30:
            return 2
        if r <= 60:
            return 3
        if r <= 80:
            return 4
        return 5
    return int(group_obj.get("initial_tier", 3))


def is_valid_listed_ticker(raw_ticker: Any) -> bool:
    t = str(raw_ticker or "").strip()
    return bool(re.fullmatch(r"\d{6}", t)) and t != "000000"


def get_corp_code_map() -> Dict[str, str]:
    cache_path = os.path.join(CACHE_DIR, f"corp_code_{TODAY_STR}.json")
    if os.path.exists(cache_path):
        cached = load_json(cache_path, {})
        if isinstance(cached, dict) and cached:
            return cached
    if not DART_API_KEY:
        return {}
    mapping: Dict[str, str] = {}
    try:
        res = SESSION.get(
            f"{DART_API_BASE}/corpCode.xml",
            params={"crtfc_key": DART_API_KEY},
            timeout=25,
        )
        res.raise_for_status()
        with zipfile.ZipFile(io.BytesIO(res.content)) as zf:
            root = ET.fromstring(zf.read("CORPCODE.xml"))
        for x in root.findall("list"):
            sc = (x.findtext("stock_code") or "").strip()
            cc = (x.findtext("corp_code") or "").strip()
            if len(sc) == 6 and cc:
                mapping[sc] = cc
        save_json(cache_path, mapping)
    except Exception as e:
        print(f"[WARN] OpenDART corpCode.xml 로드 실패: {e}")
    return mapping


def _parse_float(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    s = str(raw).replace(",", "").replace("배", "").replace("%", "").replace("원", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def fetch_naver_quote(ticker: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {"price": None, "per": None, "pbr": None, "div_yield": None}
    try:
        r1 = SESSION.get(f"{NAVER_M_BASE}/{ticker}/basic", timeout=7).json()
        p_raw = str(r1.get("closePrice", "")).replace(",", "").strip()
        if p_raw.isdigit():
            out["price"] = int(p_raw)
    except Exception:
        pass
    try:
        r2 = SESSION.get(f"{NAVER_M_BASE}/{ticker}/integration", timeout=7).json()
        for item in r2.get("totalInfos") or []:
            code = item.get("code", "")
            val = _parse_float(item.get("value"))
            if code == "per":
                out["per"] = val
            elif code == "pbr":
                out["pbr"] = val
            elif code == "dividendYieldRatio":
                out["div_yield"] = val
    except Exception:
        pass
    return out


def fetch_today_disclosures(corp_code: str, bgn_de: str = TODAY_STR) -> List[Dict[str, str]]:
    if not DART_API_KEY or not corp_code:
        return []
    try:
        res = SESSION.get(
            f"{DART_API_BASE}/list.json",
            params={
                "crtfc_key": DART_API_KEY,
                "corp_code": corp_code,
                "bgn_de": bgn_de,
                "end_de": TODAY_STR,
                "page_count": 10,
            },
            timeout=10,
        ).json()
        if isinstance(res, dict) and res.get("status") == "000":
            return [
                {
                    "date": (d.get("rcept_dt") or "").strip(),
                    "report_nm": (d.get("report_nm") or "").strip(),
                    "rcept_no": (d.get("rcept_no") or "").strip(),
                    "url": f"{DART_VIEW_BASE}{(d.get('rcept_no') or '').strip()}",
                }
                for d in (res.get("list") or [])
            ]
    except Exception:
        pass
    return []


def build_html_report(
    mode: str,
    tier_rows: Dict[int, List[Dict[str, Any]]],
    promoted_count: int,
    total_evaluated: int,
) -> str:
    mode_upper = mode.upper()
    kpi_cards = []
    for t in range(1, 6):
        cnt = len(tier_rows.get(t, []))
        kpi_cards.append(
            f'<td style="background:#1e3a5f;color:#ffffff;padding:10px;border-radius:6px;text-align:center;width:16%;">'
            f'<div style="font-size:11px;opacity:0.95;">{html.escape(TIER_LABELS[t])}</div>'
            f'<div style="font-size:18px;font-weight:700;margin-top:2px;">{cnt}종목</div></td>'
        )
    kpi_cards.append(
        f'<td style="background:#8b3a3a;color:#ffffff;padding:10px;border-radius:6px;text-align:center;width:16%;">'
        f'<div style="font-size:11px;opacity:0.95;">동적 승격/포착</div>'
        f'<div style="font-size:18px;font-weight:700;margin-top:2px;">{promoted_count}건</div></td>'
    )

    sections = []
    for t in range(1, 6):
        rows = tier_rows.get(t, [])
        label = TIER_LABELS[t]
        header = (
            f'<h3 style="margin:20px 0 8px;font-size:15px;color:#111827;">'
            f'[표 {t}] {html.escape(label)} 기업집단 상장사 현황 (총 {len(rows)}종목)</h3>'
        )
        thead = (
            '<tr style="background:#f3f4f6;font-size:12px;color:#374151;">'
            '<th style="padding:8px;border:1px solid #d1d5db;width:6%;">순위</th>'
            '<th style="padding:8px;border:1px solid #d1d5db;width:22%;">집단·종목명(네이버금융)</th>'
            '<th style="padding:8px;border:1px solid #d1d5db;width:18%;">현재가 밸류에이션</th>'
            '<th style="padding:8px;border:1px solid #d1d5db;width:18%;">종목점수·실행등급</th>'
            '<th style="padding:8px;border:1px solid #d1d5db;width:24%;">DART 공시 및 포착 사유</th>'
            '<th style="padding:8px;border:1px solid #d1d5db;width:12%;">시그널·이동</th>'
            '</tr>'
        )
        if rows:
            trs = []
            for idx, r in enumerate(rows, 1):
                nv_url = f"{NAVER_PC_BASE}{r['ticker']}"
                d_html = (
                    "<br/>".join(
                        f'<a href="{html.escape(d["url"])}" target="_blank" style="color:#1d4ed8;text-decoration:none;">'
                        f'{html.escape(d["report_nm"])}</a>'
                        for d in r["disclosures"][:2]
                    )
                    if r["disclosures"]
                    else "당일 특이 공시 없음"
                )
                price_txt = f"{r['price']:,}원" if r["price"] is not None else "N/A"
                per_txt = f"{r['per']:.2f}x" if r["per"] is not None else "N/A"
                pbr_txt = f"{r['pbr']:.2f}x" if r["pbr"] is not None else "N/A"
                dy_txt = f"{r['div_yield']:.2f}%" if r["div_yield"] is not None else "N/A"
                trs.append(
                    '<tr style="font-size:12px;color:#111827;vertical-align:top;">'
                    f'<td style="padding:8px;border:1px solid #d1d5db;text-align:center;">{idx}</td>'
                    f'<td style="padding:8px;border:1px solid #d1d5db;">'
                    f'<div style="color:#6b7280;font-size:11px;">{html.escape(r["group_name"])} (순위 {r["group_rank"]})</div>'
                    f'<a href="{nv_url}" target="_blank" style="font-weight:700;color:#111827;text-decoration:none;">'
                    f'{html.escape(r["name"])}({r["ticker"]})</a></td>'
                    f'<td style="padding:8px;border:1px solid #d1d5db;">'
                    f'<div><b>{price_txt}</b></div>'
                    f'<div style="color:#4b5563;">PER {per_txt} PBR {pbr_txt}</div>'
                    f'<div style="color:#4b5563;">배당 {dy_txt}</div></td>'
                    f'<td style="padding:8px;border:1px solid #d1d5db;">'
                    f'<div><b>{r["total_score"]:.2f}/30점</b></div>'
                    f'<div style="color:#4b5563;">가치 {r["val_score"]:.2f}·배당 {r["div_score"]:.2f}·성장 {r["growth_score"]:.2f}</div>'
                    f'<div style="color:#374151;font-weight:600;">{html.escape(r["signal"])}</div></td>'
                    f'<td style="padding:8px;border:1px solid #d1d5db;">{d_html}</td>'
                    f'<td style="padding:8px;border:1px solid #d1d5db;text-align:center;">'
                    f'<div style="font-weight:700;">{html.escape(r["signal"])}</div>'
                    f'<div style="color:#4b5563;font-size:11px;">{html.escape(r["move_label"])}</div></td>'
                    '</tr>'
                )
            tbody = "\n".join(trs)
        else:
            tbody = (
                '<tr><td colspan="6" style="padding:14px;border:1px solid #d1d5db;text-align:center;color:#6b7280;font-size:12px;">'
                '당일 평가 대상 상장사 및 신규 공시 포착 내역 없음 (0종목)</td></tr>'
            )
        sections.append(f'{header}<table style="width:100%;border-collapse:collapse;">{thead}{tbody}</table>')

    return f"""<!DOCTYPE html>
<html lang="ko">
<head><meta charset="utf-8" /><title>KR 지배구조 트래커 {TODAY_DASH}</title></head>
<body style="font-family:Apple SD Gothic Neo,Malgun Gothic,sans-serif;color:#111827;max-width:1100px;margin:0 auto;padding:16px;">
  <h2 style="margin:0 0 6px;font-size:18px;">[{NOW_KST} {mode_upper}] KR 기업집단 지배구조 30점 가치평가 리포트</h2>
  <div style="font-size:12px;color:#4b5563;margin-bottom:14px;">
    평가 총 {total_evaluated}종목 · 승격 {promoted_count}건
  </div>
  <table style="width:100%;border-spacing:6px;margin-bottom:10px;"><tr>{"".join(kpi_cards)}</tr></table>
  {"".join(sections)}
</body>
</html>"""


def send_email(subject: str, html_body: str) -> None:
    if not NAVER_APP_PASS:
        print("[INFO] NAVER_APP_PASS 미설정 — 이메일 발송을 건너뜁니다.")
        return
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = NAVER_EMAIL
    msg["To"] = RECEIVER_EMAIL
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    with smtplib.SMTP_SSL("smtp.naver.com", 465, timeout=20) as server:
        server.login(NAVER_EMAIL, NAVER_APP_PASS)
        server.sendmail(NAVER_EMAIL, [RECEIVER_EMAIL], msg.as_string())
    print(f"[OK] 메일 발송 완료 -> {RECEIVER_EMAIL}")


def run(mode: str = "close", dry_run: bool = False) -> Dict[str, Any]:
    rules = load_json(CONFIG_PATH, {})
    annual = load_json(ANNUAL_PATH, {"groups": {}})
    groups = annual.get("groups") or (FALLBACK_GROUPS if dry_run else {})
    state = load_json(STATE_PATH, {"cluster_tiers": {}})
    cluster_tiers: Dict[str, int] = {
        str(k): int(v) for k, v in (state.get("cluster_tiers") or {}).items()
    }

    clusters_cfg = rules.get("clusters", {})
    allowed_tiers = {
        int(t_str)
        for t_str, cfg in clusters_cfg.items()
        if mode in (cfg.get("modes") or ["close"])
    } or {1, 2, 3, 4, 5}

    corp_map = {} if dry_run else get_corp_code_map()
    tier_rows: Dict[int, List[Dict[str, Any]]] = {t: [] for t in range(1, 6)}
    promoted_count = 0
    total_evaluated = 0

    for g_id, g in groups.items():
        g_name = g.get("group_name", g_id)
        g_rank = g.get("rank", "-")
        init_tier = resolve_initial_tier(g, rules)

        for comp in g.get("listed_companies", []):
            tkr = str(comp.get("ticker", "")).strip()
            if not is_valid_listed_ticker(tkr):
                continue

            name = str(comp.get("name", tkr)).strip()
            curr_tier = int(cluster_tiers.get(tkr, init_tier))
            if curr_tier not in allowed_tiers:
                continue

            if dry_run:
                quote = {"price": 10000, "per": 5.5, "pbr": 0.45, "div_yield": 4.0}
                disclosures = []
                metrics = {
                    "per": quote["per"],
                    "pbr": quote["pbr"],
                    "div_yield_pct": quote["div_yield"],
                    "payout_ratio_pct": 35.0,
                    "roe_pct": 16.0,
                    "opm_pct": 15.0,
                    "debt_ratio_pct": 45.0,
                    "has_red_flag": False,
                }
            else:
                quote = fetch_naver_quote(tkr)
                disclosures = fetch_today_disclosures(corp_map.get(tkr, ""), bgn_de=TODAY_STR)
                has_rf = any(d.get("is_red_flag") for d in disclosures)
                metrics = {
                    "per": quote["per"],
                    "pbr": quote["pbr"],
                    "div_yield_pct": quote["div_yield"],
                    "payout_ratio_pct": None,
                    "roe_pct": None,
                    "opm_pct": None,
                    "debt_ratio_pct": None,
                    "has_red_flag": has_rf,
                }

            scored = score_stock_30(metrics, rules)
            promo_tier, reasons = classify_cluster_promotion(curr_tier, disclosures, rules)
            move_label = f"{curr_tier}군 유지"
            if promo_tier < curr_tier:
                move_label = f"{curr_tier}군→{promo_tier}군 승격"
                curr_tier = promo_tier
                promoted_count += 1
            cluster_tiers[tkr] = curr_tier

            tier_rows[curr_tier].append({
                "group_name": g_name,
                "group_rank": g_rank,
                "ticker": tkr,
                "name": name,
                "price": quote["price"],
                "per": quote["per"],
                "pbr": quote["pbr"],
                "div_yield": quote["div_yield"],
                "total_score": scored["total_30"],
                "val_score": scored["value_10"],
                "div_score": scored["dividend_10"],
                "growth_score": scored["growth_10"],
                "signal": scored["signal"],
                "disclosures": disclosures,
                "move_label": move_label,
                "reasons": reasons,
            })
            total_evaluated += 1

    for t in range(1, 6):
        tier_rows[t].sort(key=lambda r: (r["total_score"], r["div_score"]), reverse=True)

    html_report = build_html_report(mode, tier_rows, promoted_count, total_evaluated)
    out_html = os.path.join(REPORT_DIR, f"kr_governance_{TODAY_STR}_{mode}.html")
    with open(out_html, "w", encoding="utf-8") as f:
        f.write(html_report)

    subject = f"[KR 지배구조 트래커] {TODAY_DASH} ({mode.upper()}) 평가 {total_evaluated}종목 · 승격 {promoted_count}건"
    if not dry_run:
        save_json(STATE_PATH, {"updated_at": NOW_KST, "mode": mode, "cluster_tiers": cluster_tiers})
        print(f"[OK] 리포트 생성: {out_html} | {subject}")
        send_email(subject, html_report)

    return {
        "mode": mode,
        "dry_run": dry_run,
        "evaluated_count": total_evaluated,
        "promoted_count": promoted_count,
        "subject": subject,
        "report_path": out_html,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="KR 기업집단 지배구조 트래커")
    parser.add_argument("--mode", choices=["pre", "mid", "close"], default="close")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    run(mode=args.mode, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
