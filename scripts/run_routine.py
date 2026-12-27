import argparse
import html
import json
import os
import smtplib
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any, Dict, List, Optional

from scoring_engine import score_stock_30, classify_cluster_promotion
from dart_collector import load_corp_map, fetch_kr_realtime, fetch_dart_recent

KST = timezone(timedelta(hours=9))
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(ROOT_DIR, "config", "rules.json")
ANNUAL_PATH = os.path.join(ROOT_DIR, "data", "annual", "conglomerates_2026.json")
TIERS_PATH = os.path.join(ROOT_DIR, "data", "state", "cluster_tiers.json")
SEEN_PATH = os.path.join(ROOT_DIR, "data", "state", "seen_rcept_nos.json")
EVENTS_LOG_PATH = os.path.join(ROOT_DIR, "data", "history", "dart_events.jsonl")
SCORE_LOG_PATH = os.path.join(ROOT_DIR, "data", "history", "score_history.jsonl")
DAILY_REPORT_DIR = os.path.join(ROOT_DIR, "reports", "daily")
LATEST_SIGNALS_PATH = os.path.join(ROOT_DIR, "reports", "latest_signals.json")

TIER_COLORS = {
    1: "#1e3a8a",  # 진파랑
    2: "#0f766e",  # 청록
    3: "#5b21b6",  # 보라
    4: "#b45309",  # 주황갈색
    5: "#334155",  # 슬레이트
}


def load_json(path: str, default: Any):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default
    return default


def save_json(path: str, data: Any):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def append_jsonl(path: str, rows: List[Dict[str, Any]]):
    if not rows:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def _fmt_num(val: Any, suffix: str = "", decimals: int = 2) -> str:
    if val is None or val == "" or str(val).upper() == "N/A":
        return "N/A"
    try:
        num = float(str(val).replace(",", ""))
        if decimals == 0:
            return f"{int(round(num)):,}{suffix}"
        return f"{num:,.{decimals}f}{suffix}"
    except (TypeError, ValueError):
        return str(val)


def send_email_if_configured(
    subject: str,
    md_body: str,
    dry_run: bool,
    html_body: Optional[str] = None,
) -> bool:
    if dry_run:
        print("[DRY_RUN] Email sending skipped.")
        return False

    smtp_email = (os.getenv("SMTP_EMAIL") or os.getenv("NAVER_EMAIL") or "").strip()
    smtp_pass = (os.getenv("SMTP_APP_PASS") or os.getenv("NAVER_APP_PASS") or "").replace(" ", "").strip()
    receiver = (os.getenv("RECEIVER_EMAIL") or smtp_email).strip()

    if not smtp_email or not smtp_pass or not receiver:
        print("[INFO] SMTP secrets not configured; skipping email.")
        return False

    host = "smtp.naver.com" if "naver.com" in smtp_email.lower() else "smtp.gmail.com"
    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = smtp_email
    msg["To"] = receiver
    msg.attach(MIMEText(md_body, "plain", "utf-8"))
    if html_body:
        msg.attach(MIMEText(html_body, "html", "utf-8"))

    # 1순위: 465 SSL -> 2순위: 587 STARTTLS 자동 폴백
    last_err = None
    for port in (465, 587):
        try:
            print(f"[SMTP] Trying {host}:{port} as {smtp_email} (pass_len={len(smtp_pass)})")
            if port == 465:
                with smtplib.SMTP_SSL(host, port, timeout=20) as server:
                    server.ehlo()
                    server.login(smtp_email, smtp_pass)
                    server.sendmail(smtp_email, [receiver], msg.as_string())
            else:
                with smtplib.SMTP(host, port, timeout=20) as server:
                    server.ehlo()
                    server.starttls()
                    server.ehlo()
                    server.login(smtp_email, smtp_pass)
                    server.sendmail(smtp_email, [receiver], msg.as_string())
            print(f"[OK] Email sent to {receiver} via {host}:{port}")
            return True
        except Exception as e:
            last_err = e
            print(f"[WARN] {host}:{port} failed: {type(e).__name__}: {e}")

    raise RuntimeError(f"SMTP 발송 실패 ({host}): {last_err}")


def build_markdown_report(
    mode: str,
    now_kst: str,
    results: List[Dict[str, Any]],
    promoted: List[Dict[str, Any]],
) -> str:
    lines = [
        f"# KR 기업집단 지배구조 · 30점 가치평가 리포트 ({mode.upper()})",
        f"- **실행 시각:** {now_kst}",
        f"- **평가 종목 수:** {len(results)}개 | **동적 승격/신규 포착:** {len(promoted)}건",
        "",
        "## 1. 종목별 30점 스코어링 & 지배구조 상태",
        "| 군집 | 집단명 | 종목명 (코드) | 현재가 | PER | PBR | 배당률 | 가치(10) | 배당(10) | 성장(10) | 총점(30) | 시그널 |",
        "| :---: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
    ]
    for r in results:
        lines.append(
            f"| {r['tier']}군 | {r['group_name']} | **{r['name']}** ({r['ticker']}) | "
            f"{r['price'] if r['price'] is not None else 'N/A'} | "
            f"{r['per'] if r['per'] is not None else 'N/A'} | "
            f"{r['pbr'] if r['pbr'] is not None else 'N/A'} | "
            f"{r['div_yield_pct'] if r['div_yield_pct'] is not None else 'N/A'} | "
            f"{r['value_10']} | {r['dividend_10']} | {r['growth_10']} | **{r['total_30']}** | `{r['signal']}` |"
        )

    if promoted:
        lines += ["", "## 2. 신규 DART 공시 포착 및 1~5군 동적 승격 내역"]
        for p in promoted:
            lines.append(
                f"- **{p['group_name']} / {p['name']} ({p['ticker']})**: "
                f"{p['old_tier']}군 → **{p['new_tier']}군** | 사유: {', '.join(p['reasons'])}"
            )
    else:
        lines += ["", "## 2. 신규 DART 공시 포착 및 동적 승격", "- 특이 변동 없음"]
    return "\n".join(lines)


def build_html_report(
    mode: str,
    now_kst: str,
    results: List[Dict[str, Any]],
    promoted: List[Dict[str, Any]],
    disclosures_by_ticker: Optional[Dict[str, List[Dict[str, Any]]]] = None,
) -> str:
    promo_map: Dict[str, Dict[str, Any]] = {}
    for p in promoted:
        promo_map[p["ticker"]] = p

    disc_map = disclosures_by_ticker or {}

    # 상단 KPI 요약 카드 (1~5군 + 동적 승격/신규 포착)
    kpi_tds = ""
    for t in (1, 2, 3, 4, 5):
        cnt = sum(1 for r in results if int(r.get("tier", 5)) == t)
        color = TIER_COLORS[t]
        kpi_tds += f"""
        <td style="background-color:{color}; color:#ffffff; padding:10px 6px; border-radius:6px; text-align:center; width:16%;">
            <div style="font-size:11px; opacity:0.95;">{t}군 기업집단</div>
            <div style="font-size:17px; font-weight:bold; margin-top:3px;">{cnt}종목</div>
        </td>"""

    kpi_tds += f"""
    <td style="background-color:#b91c1c; color:#ffffff; padding:10px 6px; border-radius:6px; text-align:center; width:20%;">
        <div style="font-size:11px; opacity:0.95;">동적 승격/포착</div>
        <div style="font-size:17px; font-weight:bold; margin-top:3px;">{len(promoted)}건</div>
    </td>"""

    # 1~5군별 컬러 헤더 테이블
    sections_html = ""
    for t in (1, 2, 3, 4, 5):
        t_rows = [r for r in results if int(r.get("tier", 5)) == t]
        t_rows.sort(key=lambda x: float(x.get("total_30") or 0.0), reverse=True)
        color = TIER_COLORS[t]

        if not t_rows:
            tbody_html = """
            <tr>
                <td colspan="6" style="padding:12px; border:1px solid #cbd5e1; text-align:center; color:#64748b; background-color:#f8fafc;">
                    당일 평가 대상 상장사 및 신규 공시 포착 내역 없음 (0종목)
                </td>
            </tr>"""
            comment_html = f"{t}군 대상 종목이 집계되면 자동으로 스코어링 표가 표시됩니다."
        else:
            tbody_html = ""
            top_row = t_rows[0]
            promo_in_tier = 0

            for rank, r in enumerate(t_rows, start=1):
                tkr = str(r["ticker"]).strip()
                name = html.escape(str(r["name"]))
                g_name = html.escape(str(r["group_name"]))
                naver_url = f"https://finance.naver.com/item/main.naver?code={tkr}"

                p_info = promo_map.get(tkr)
                d_list = disc_map.get(tkr, [])

                if p_info or d_list:
                    promo_in_tier += 1
                    disc_lines = []
                    if p_info:
                        move_html = f"{p_info['old_tier']}군 → <b>{p_info['new_tier']}군</b>"
                        for reason in p_info.get("reasons", []):
                            disc_lines.append(f"<span style='color:#7e22ce; font-weight:bold;'>{html.escape(str(reason))}</span>")
                    else:
                        move_html = f"{t}군 유지"

                    for d in d_list[:3]:
                        rno = str(d.get("rcept_no") or "").strip()
                        rnm = html.escape(str(d.get("report_nm") or "공시 원문"))
                        if rno:
                            d_url = f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rno}"
                            disc_lines.append(
                                f'<a href="{d_url}" target="_blank" style="color:#0b57d0; text-decoration:none; font-weight:bold;">{rnm}</a>'
                            )
                        else:
                            disc_lines.append(f"<b>{rnm}</b>")

                    disc_html = "<br>".join(disc_lines) if disc_lines else "신규 공시 포착"
                    row_bg = "#f0f7ff"
                else:
                    disc_html = '<span style="color:#64748b;">당일 특이 공시 없음</span>'
                    move_html = f"{t}군 유지"
                    row_bg = "#ffffff" if rank % 2 == 1 else "#f8fafc"

                total = float(r.get("total_30") or 0.0)
                if total >= 20.0:
                    grade_html = '<span style="color:#15803d; font-weight:bold;">[★ 최우선 매수검토]</span>'
                elif total >= 15.0:
                    grade_html = '<span style="color:#0b57d0; font-weight:bold;">[○ 유효 매수검토]</span>'
                else:
                    grade_html = '<span style="color:#64748b; font-weight:bold;">[▲ 저득점·관망]</span>'

                sig = str(r.get("signal") or "AVOID")
                sig_color = "#b91c1c" if sig == "AVOID" else ("#15803d" if ("BUY" in sig or "STRONG" in sig) else "#0b57d0")

                tbody_html += f"""
                <tr style="background-color:{row_bg};">
                    <td style="padding:8px; border:1px solid #cbd5e1; text-align:center; font-weight:bold;">{rank}</td>
                    <td style="padding:8px; border:1px solid #cbd5e1; white-space:nowrap;">
                        <span style="color:#475569; font-size:11px;">{g_name}</span><br>
                        <a href="{naver_url}" target="_blank" style="color:#0b57d0; text-decoration:none; font-weight:bold;">{name}({html.escape(tkr)})</a>
                    </td>
                    <td style="padding:8px; border:1px solid #cbd5e1; white-space:nowrap; font-size:12px;">
                        <b>{_fmt_num(r.get('price'), '원', 0)}</b><br>
                        PER {_fmt_num(r.get('per'), 'x')} · PBR {_fmt_num(r.get('pbr'), 'x')}<br>
                        배당 {_fmt_num(r.get('div_yield_pct'), '%')}
                    </td>
                    <td style="padding:8px; border:1px solid #cbd5e1; white-space:nowrap; font-size:12px;">
                        <b>{_fmt_num(total, '/30점', 1)}</b><br>
                        <span style="color:#475569;">가치 {_fmt_num(r.get('value_10'), '', 1)} · 배당 {_fmt_num(r.get('dividend_10'), '', 1)} · 성장 {_fmt_num(r.get('growth_10'), '', 1)}</span><br>
                        {grade_html}
                    </td>
                    <td style="padding:8px; border:1px solid #cbd5e1; font-size:12px;">{disc_html}</td>
                    <td style="padding:8px; border:1px solid #cbd5e1; text-align:center; white-space:nowrap; font-size:12px;">
                        <span style="color:{sig_color}; font-weight:bold;">{html.escape(sig)}</span><br>
                        <span style="color:#334155;">{move_html}</span>
                    </td>
                </tr>"""

            comment_html = (
                f"{t}군 최상위 종목은 <b>{html.escape(str(top_row['name']))}({html.escape(str(top_row['ticker']))})</b>"
                f" [{_fmt_num(top_row.get('total_30'), '점', 1)} · PBR {_fmt_num(top_row.get('pbr'), 'x')} · "
                f"배당 {_fmt_num(top_row.get('div_yield_pct'), '%')}]이며, 공시 포착/승격 {promo_in_tier}종목입니다. "
                f"총점 15점 미만 종목은 저득점 관망(AVOID)으로 대응합니다."
            )

        sections_html += f"""
        <div style="margin-top:20px;">
            <div style="background-color:{color}; color:#ffffff; padding:8px 12px; border-radius:4px 4px 0 0; font-size:14px; font-weight:bold;">
                [표 {t}] {t}군 기업집단 상장사 현황 (총 {len(t_rows)}종목)
            </div>
            <table style="border-collapse:collapse; width:100%; font-size:12.5px; color:#0f172a;">
                <thead>
                    <tr style="background-color:#f1f5f9; color:#0f172a;">
                        <th style="padding:7px; border:1px solid #cbd5e1; width:6%;">순위</th>
                        <th style="padding:7px; border:1px solid #cbd5e1; width:18%;">집단 · 종목명(네이버금융)</th>
                        <th style="padding:7px; border:1px solid #cbd5e1; width:20%;">현재가 · 밸류에이션</th>
                        <th style="padding:7px; border:1px solid #cbd5e1; width:21%;">종목점수 · 실행등급</th>
                        <th style="padding:7px; border:1px solid #cbd5e1;">DART 공시 및 포착 사유</th>
                        <th style="padding:7px; border:1px solid #cbd5e1; width:12%;">시그널 · 이동</th>
                    </tr>
                </thead>
                <tbody>{tbody_html}</tbody>
            </table>
            <div style="padding:7px 10px; background-color:#f8fafc; border:1px solid #cbd5e1; border-top:none; border-left:3px solid {color}; font-size:12px; color:#334155;">
                <b>[{t}군 점검 코멘트]</b> {comment_html}
            </div>
        </div>"""

    return f"""<!DOCTYPE html>
<html lang="ko">
<head><meta charset="utf-8"></head>
<body style="margin:0; padding:12px; background-color:#ffffff;">
    <div style="font-family:'Malgun Gothic', Arial, sans-serif; max-width:1040px; margin:0 auto; color:#0f172a;">
        <h2 style="margin:0 0 6px 0; color:#0f172a; border-bottom:2px solid #0f172a; padding-bottom:8px;">
            [{html.escape(now_kst)} · {html.escape(mode.upper())}] KR 기업집단 지배구조 · 30점 가치평가 리포트
        </h2>
        <p style="font-size:12px; color:#475569; margin:6px 0 10px 0;">
            종목명 클릭 → 네이버 금융 · 공시명 클릭 → DART 원문 |
            <b>실전 필터:</b> 20점↑ 최우선 · 15점↑ 유효 · 15점 미만 관망/AVOID
        </p>
        <table style="width:100%; border-collapse:separate; border-spacing:5px; margin-bottom:8px;">
            <tr>{kpi_tds}</tr>
        </table>
        {sections_html}
    </div>
</body>
</html>"""


def run(mode: str = "close", dry_run: bool = False) -> Dict[str, Any]:
    now_dt = datetime.now(KST)
    now_kst = now_dt.strftime("%Y-%m-%d %H:%M:%S KST")
    today_dash = now_dt.strftime("%Y-%m-%d")

    rules = load_json(CONFIG_PATH, {})
    annual = load_json(ANNUAL_PATH, {"groups": {}})
    cluster_tiers = load_json(TIERS_PATH, {})
    seen_rcepts = set(load_json(SEEN_PATH, []))

    dart_key = os.getenv("DART_API_KEY", "").strip()
    corp_map = load_corp_map(dart_key) if (dart_key and not dry_run) else {}

    active_tiers = {
        int(k) for k, v in rules.get("clusters", {}).items()
        if mode in v.get("modes", [])
    }

    results: List[Dict[str, Any]] = []
    promoted: List[Dict[str, Any]] = []
    new_events: List[Dict[str, Any]] = []
    score_rows: List[Dict[str, Any]] = []
    disclosures_by_ticker: Dict[str, List[Dict[str, Any]]] = {}
    red_flags = rules.get("promotion_rules", {}).get("red_flag_keywords", [])

    for g_id, g in annual.get("groups", {}).items():
        g_name = g.get("group_name", g_id)
        init_tier = int(g.get("initial_tier", 3))
        for comp in g.get("listed_companies", []):
            tkr = comp["ticker"]
            name = comp["name"]
            curr_tier = int(cluster_tiers.get(tkr, init_tier))

            recent_disc = []
            if dart_key and not dry_run:
                recent_disc = fetch_dart_recent(dart_key, corp_map.get(tkr, ""), days=7)
            unseen = [d for d in recent_disc if d["rcept_no"] not in seen_rcepts]

            if unseen:
                disclosures_by_ticker[tkr] = unseen

            new_tier, reasons = classify_cluster_promotion(curr_tier, unseen, rules)
            if new_tier < curr_tier or reasons:
                promoted.append({
                    "group_name": g_name,
                    "ticker": tkr,
                    "name": name,
                    "old_tier": curr_tier,
                    "new_tier": new_tier,
                    "reasons": reasons,
                })
            cluster_tiers[tkr] = new_tier

            for d in unseen:
                seen_rcepts.add(d["rcept_no"])
                new_events.append({
                    "captured_at": now_kst,
                    "group_name": g_name,
                    "ticker": tkr,
                    "name": name,
                    **d,
                })

            # 현재 실행 모드 대상 군집이거나, 신규 승격/공시가 발생한 종목만 30점 평가
            if (new_tier not in active_tiers) and not unseen and not dry_run:
                continue

            if dry_run:
                metrics = {
                    "price": 50000, "per": 9.5, "pbr": 0.65,
                    "div_yield_pct": 3.5, "payout_ratio_pct": 30.0,
                    "roe_pct": 11.0, "opm_pct": 10.5, "debt_ratio_pct": 65.0,
                    "has_red_flag": False,
                }
            else:
                metrics = fetch_kr_realtime(tkr)
                metrics["has_red_flag"] = any(
                    any(rf in (d.get("report_nm") or "") for rf in red_flags)
                    for d in unseen
                )

            scored = score_stock_30(metrics, rules)
            row = {
                "date": today_dash,
                "mode": mode,
                "tier": new_tier,
                "group_name": g_name,
                "ticker": tkr,
                "name": name,
                "owner_stake_pct": comp.get("owner_stake_pct"),
                "price": metrics.get("price"),
                "per": metrics.get("per"),
                "pbr": metrics.get("pbr"),
                "div_yield_pct": metrics.get("div_yield_pct"),
                **scored,
            }
            results.append(row)
            score_rows.append(row)

    results.sort(key=lambda x: (x["tier"], -x["total_30"]))

    save_json(TIERS_PATH, cluster_tiers)
    save_json(SEEN_PATH, sorted(seen_rcepts))
    append_jsonl(EVENTS_LOG_PATH, new_events)
    append_jsonl(SCORE_LOG_PATH, score_rows)

    md_text = build_markdown_report(mode, now_kst, results, promoted)
    html_text = build_html_report(mode, now_kst, results, promoted, disclosures_by_ticker)

    os.makedirs(DAILY_REPORT_DIR, exist_ok=True)
    report_path = os.path.join(DAILY_REPORT_DIR, f"{today_dash}_{mode}.md")
    html_report_path = os.path.join(DAILY_REPORT_DIR, f"{today_dash}_{mode}.html")
    with open(report_path, "w", encoding="utf-8") as f:
        f.write(md_text)
    with open(html_report_path, "w", encoding="utf-8") as f:
        f.write(html_text)

    summary = {
        "updated_at": now_kst,
        "mode": mode,
        "dry_run": dry_run,
        "evaluated_count": len(results),
        "promoted_count": len(promoted),
        "new_events_count": len(new_events),
        "top_signals": results[:10],
        "report_path": report_path,
        "html_report_path": html_report_path,
    }
    save_json(LATEST_SIGNALS_PATH, summary)

    subject = f"[KR 지배구조 트래커] {today_dash} ({mode.upper()}) 평가 {len(results)}종목 · 승격 {len(promoted)}건"
    send_email_if_configured(subject, md_text, dry_run=dry_run, html_body=html_text)
    print(
        f"[DONE] mode={mode} evaluated={len(results)} promoted={len(promoted)} "
        f"report={report_path} html={html_report_path}"
    )
    return summary


def main():
    parser = argparse.ArgumentParser(description="KR Governance 3x Daily Tracker")
    parser.add_argument("--mode", choices=["pre", "mid", "close"], default="close")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    run(mode=args.mode, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
