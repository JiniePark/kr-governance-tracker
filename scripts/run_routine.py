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

# ==============================================================================
# 1. 경로 및 환경변수 설정
# ==============================================================================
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

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Mozilla/5.0 (compatible; KRGovernanceTracker/2.2)"})


# ==============================================================================
# 2. 설정/상태 로드 및 1~102위 구간 매핑
# ==============================================================================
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


# ==============================================================================
# 3. 시세(네이버 금융) 및 공시(OpenDART) 수집
# ==============================================================================
def get_corp_code_map() -> Dict[str, str]:
    cache_path = os.path.join(CACHE_DIR, f"corp_code_{TODAY_STR}.json")
    if os.path.exists(cache_path):
        cached = load_json(cache_path, {})
        if isinstance(cached, dict) and cached:
            return cached

    mapping: Dict[str, str] = {}
    if not DART_API_KEY:
        return mapping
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
                    "title": (d.get("report_nm") or "").strip(),
                    "rcept_no": (d.get("rcept_no") or "").strip(),
                    "url": f"{DART_VIEW_BASE}{(d.get('rcept_no') or '').strip()}",
                }
                for d in (res.get("list") or [])
            ]
    except Exception:
        pass
    return []


# ==============================================================================
# 4. 30점 가치평가 및 동적 승격/신호 판정
# ==============================================================================
def score_30_points(
    per: Optional[float],
    pbr: Optional[float],
    div_yield: Optional[float],
    growth_bonus: float = 0.0,
) -> Tuple[float, float, float, float]:
    val_score = 0.0
    if pbr is not None:
        if pbr <= 0.5:
            val_score += 5.0
        elif pbr <= 0.8:
            val_score += 4.0
        elif pbr <= 1.2:
            val_score += 3.0
        elif pbr <= 2.0:
            val_score += 2.0
        else:
            val_score += 1.0
    if per is not None and per > 0:
        if per <= 5.0:
            val_score += 5.0
        elif per <= 10.0:
            val_score += 4.0
        elif per <= 15.0:
            val_score += 3.0
        elif per <= 25.0:
            val_score += 2.0
        else:
            val_score += 1.0
    val_score = min(10.0, round(val_score, 1))

    div_score = 0.0
    if div_yield is not None and div_yield > 0:
        if div_yield >= 5.0:
            div_score = 10.0
        elif div_yield >= 3.5:
            div_score = 7.0
        elif div_yield >= 3.0:
            div_score = 5.0
        elif div_yield >= 2.0:
            div_score = 3.0
        elif div_yield >= 1.5:
            div_score = 2.0
        else:
            div_score = 0.5
    div_score = round(div_score, 1)

    g_score = min(10.0, round(growth_bonus, 1))
    total = round(val_score + div_score + g_score, 1)
    return total, val_score, div_score, g_score


def classify_signal(total: float, has_red_flag: bool, rules: Dict[str, Any]) -> Tuple[str, str]:
    sc = rules.get("scoring_30") or rules.get("scoring") or {}
    prio_th = float(sc.get("priority_threshold", 20.0))
    valid_th = float(sc.get("valid_threshold", 15.0))
    if has_red_flag:
        return "RED_FLAG", "[경고·리스크]"
    if total >= prio_th:
        return "BUY_PRIORITY", "[최우선·매수검토]"
    if total >= valid_th:
        return "WATCH_VALID", "[유효·분할관심]"
    return "AVOID", "[▲저득점·관망]"


# ==============================================================================
# 5. HTML 리포트 생성 및 메일 발송
# ==============================================================================
def _fmt_price(price: Optional[int]) -> str:
    return f"{price:,}원" if price is not None else "N/A"


def _fmt_x(val: Optional[float]) -> str:
    return f"{val:.2f}x" if val is not None else "N/A"


def _fmt_pct(val: Optional[float]) -> str:
    return f"{val:.2f}%" if val is not None else "N/A"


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
            '<th style="padding:8px;border:1px solid #d1d5db;width:20%;">집단·종목명(네이버금융)</th>'
            '<th style="padding:8px;border:1px solid #d1d5db;width:18%;">현재가 밸류에이션</th>'
            '<th style="padding:8px;border:1px solid #d1d5db;width:18%;">종목점수·실행등급</th>'
            '<th style="padding:8px;border:1px solid #d1d5db;width:26%;">DART 공시 및 포착 사유</th>'
            '<th style="padding:8px;border:1px solid #d1d5db;width:12%;">시그널·이동</th>'
            '</tr>'
        )
        if rows:
            trs = []
            for idx, r in enumerate(rows, 1):
                nv_url = f"{NAVER_PC_BASE}{r['ticker']}"
                if r["disclosures"]:
                    d_html = "<br/>".join(
                        f'<a href="{html.escape(d["url"])}" target="_blank" style="color:#1d4ed8;text-decoration:none;">'
                        f'{html.escape(d["title"])}</a>'
                        for d in r["disclosures"][:2]
                    )
                else:
                    d_html = "당일 특이 공시 없음"

                trs.append(
                    '<tr style="font-size:12px;color:#111827;vertical-align:top;">'
                    f'<td style="padding:8px;border:1px solid #d1d5db;text-align:center;">{idx}</td>'
                    f'<td style="padding:8px;border:1px solid #d1d5db;">'
                    f'<div style="color:#6b7280;font-size:11px;">{html.escape(r["group_name"])} (순위 {r["group_rank"]})</div>'
                    f'<a href="{nv_url}" target="_blank" style="font-weight:700;color:#111827;text-decoration:none;">'
                    f'{html.escape(r["name"])}({r["ticker"]})</a></td>'
                    f'<td style="padding:8px;border:1px solid #d1d5db;">'
                    f'<div><b>{_fmt_price(r["price"])}</b></div>'
                    f'<div style="color:#4b5563;">PER {_fmt_x(r["per"])} PBR {_fmt_x(r["pbr"])}</div>'
                    f'<div style="color:#4b5563;">배당 {_fmt_pct(r["div_yield"])}</div></td>'
                    f'<td style="padding:8px;border:1px solid #d1d5db;">'
                    f'<div><b>{r["total_score"]:.1f}/30점</b></div>'
                    f'<div style="color:#4b5563;">가치 {r["val_score"]:.1f}·배당 {r["div_score"]:.1f}·성장 {r["growth_score"]:.1f}</div>'
                    f'<div style="color:#374151;font-weight:600;">{html.escape(r["grade_label"])}</div></td>'
                    f'<td style="padding:8px;border:1px solid #d1d5db;">{d_html}</td>'
                    f'<td style="padding:8px;border:1px solid #d1d5db;text-align:center;">'
                    f'<div style="font-weight:700;">{html.escape(r["signal"])}</div>'
                    f'<div style="color:#4b5563;font-size:11px;">{html.escape(r["move_label"])}</div></td>'
                    '</tr>'
                )
            top = rows[0]
            comment = (
                f'<div style="margin:6px 0 14px;padding:8px 10px;background:#f9fafb;border-left:3px solid #1e3a5f;font-size:12px;">'
                f'<b>[{t}군 점검 코멘트]</b> {t}군 최상위 종목은 {html.escape(top["name"])}({top["ticker"]}) '
                f'[{top["total_score"]:.1f}점 PBR {_fmt_x(top["pbr"])} 배당 {_fmt_pct(top["div_yield"])}]이며, '
                f'평가 대상은 총 {len(rows)}종목입니다. 총점 15점 미만 종목은 저득점 관망(AVOID)으로 대응합니다.</div>'
            )
            tbody = "\n".join(trs)
        else:
            tbody = (
                '<tr><td colspan="6" style="padding:14px;border:1px solid #d1d5db;text-align:center;color:#6b7280;font-size:12px;">'
                '당일 평가 대상 상장사 및 신규 공시 포착 내역 없음 (0종목)</td></tr>'
            )
            comment = (
                f'<div style="margin:6px 0 14px;padding:8px 10px;background:#f9fafb;border-left:3px solid #9ca3af;font-size:12px;color:#4b5563;">'
                f'<b>[{t}군 점검 코멘트]</b> {t}군 대상 상장사가 집계되면 자동으로 스코어링 표가 표시됩니다.</div>'
            )

        sections.append(
            f'{header}<table style="width:100%;border-collapse:collapse;">{thead}{tbody}</table>{comment}'
        )

    return f"""<!DOCTYPE html>
<html lang="ko">
<head><meta charset="utf-8" /><title>KR 지배구조 트래커 {TODAY_DASH}</title></head>
<body style="font-family:Apple SD Gothic Neo,Malgun Gothic,sans-serif;color:#111827;max-width:1100px;margin:0 auto;padding:16px;">
  <h2 style="margin:0 0 6px;font-size:18px;">[{NOW_KST} {mode_upper}] KR 기업집단 지배구조 30점 가치평가 리포트</h2>
  <div style="font-size:12px;color:#4b5563;margin-bottom:14px;">
    종목명 클릭 → 네이버 금융 · 공시명 클릭 → DART 원문 | 실전 필터: 20점↑ 최우선 · 15점↑ 유효 · 15점 미만 관망/AVOID
    | 평가 총 {total_evaluated}종목 · 승격 {promoted_count}건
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


# ==============================================================================
# 6. 메인 실행 루틴 (dry_run 및 테스트 요약 키 호환)
# ==============================================================================
def run(mode: str = "close", dry_run: bool = False) -> Dict[str, Any]:
    rules = load_json(CONFIG_PATH, {})
    annual = load_json(ANNUAL_PATH, {"groups": {}})
    state = load_json(STATE_PATH, {"cluster_tiers": {}})
    cluster_tiers: Dict[str, int] = {
        str(k): int(v) for k, v in (state.get("cluster_tiers") or {}).items()
    }

    clusters_cfg = rules.get("clusters", {})
    allowed_tiers = {
        int(t_str)
        for t_str, cfg in clusters_cfg.items()
        if mode in (cfg.get("modes") or ["close"])
    }
    if not allowed_tiers:
        allowed_tiers = {1, 2, 3, 4, 5}

    promo_cfg = rules.get("promotion_rules", {})
    pos_kw = promo_cfg.get("positive_keywords") or promo_cfg.get("tier1_keywords") or []
    red_kw = promo_cfg.get("red_flag_keywords") or []

    corp_map = {} if dry_run else get_corp_code_map()
    tier_rows: Dict[int, List[Dict[str, Any]]] = {t: [] for t in range(1, 6)}
    promoted_count = 0
    total_evaluated = 0

    for g_id, g in annual.get("groups", {}).items():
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

            quote = (
                {"price": 10000, "per": 8.0, "pbr": 0.7, "div_yield": 3.0}
                if dry_run
                else fetch_naver_quote(tkr)
            )
            disclosures = (
                []
                if dry_run
                else fetch_today_disclosures(corp_map.get(tkr, ""), bgn_de=TODAY_STR)
            )

            has_pos = any(any(k in d["title"] for k in pos_kw) for d in disclosures)
            has_red = any(any(k in d["title"] for k in red_kw) for d in disclosures)
            growth_bonus = 2.0 if has_pos else 0.0

            total_score, val_score, div_score, g_score = score_30_points(
                per=quote["per"],
                pbr=quote["pbr"],
                div_yield=quote["div_yield"],
                growth_bonus=growth_bonus,
            )
            signal, grade_label = classify_signal(total_score, has_red, rules)

            move_label = f"{curr_tier}군 유지"
            if has_pos and not has_red and curr_tier > 1:
                new_tier = curr_tier - 1
                cluster_tiers[tkr] = new_tier
                move_label = f"{curr_tier}군→{new_tier}군 승격"
                curr_tier = new_tier
                promoted_count += 1
            else:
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
                "total_score": total_score,
                "val_score": val_score,
                "div_score": div_score,
                "growth_score": g_score,
                "grade_label": grade_label,
                "disclosures": disclosures,
                "signal": signal,
                "move_label": move_label,
            })
            total_evaluated += 1

    for t in range(1, 6):
        tier_rows[t].sort(key=lambda r: (r["total_score"], r["div_score"]), reverse=True)

    html_report = build_html_report(mode, tier_rows, promoted_count, total_evaluated)
    out_html = os.path.join(REPORT_DIR, f"kr_governance_{TODAY_STR}_{mode}.html")
    subject = f"[KR 지배구조 트래커] {TODAY_DASH} ({mode.upper()}) 평가 {total_evaluated}종목 · 승격 {promoted_count}건"

    if not dry_run:
        save_json(
            STATE_PATH,
            {"updated_at": NOW_KST, "mode": mode, "cluster_tiers": cluster_tiers},
        )
        with open(out_html, "w", encoding="utf-8") as f:
            f.write(html_report)
        print(f"[OK] 리포트 생성: {out_html} | {subject}")
        send_email(subject, html_report)

    return {
        "mode": mode,
        "dry_run": dry_run,
        "evaluated": total_evaluated,
        "evaluated_count": total_evaluated,
        "promoted": promoted_count,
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
