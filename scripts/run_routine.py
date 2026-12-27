import argparse
import json
import os
import smtplib
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Dict, Any, List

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


def send_email_if_configured(subject: str, md_body: str, dry_run: bool) -> bool:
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
    msg["Subject"] = subject
    msg["From"] = smtp_email
    msg["To"] = receiver
    msg.attach(MIMEText(md_body, "plain", "utf-8"))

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


def build_markdown_report(mode: str, now_kst: str, results: List[Dict[str, Any]], promoted: List[Dict[str, Any]]) -> str:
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
            lines.append(f"- **{p['group_name']} / {p['name']} ({p['ticker']})**: {p['old_tier']}군 → **{p['new_tier']}군** | 사유: {', '.join(p['reasons'])}")
    else:
        lines += ["", "## 2. 신규 DART 공시 포착 및 동적 승격", "- 특이 변동 없음"]
    return "\n".join(lines)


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
    os.makedirs(DAILY_REPORT_DIR, exist_ok=True)
    report_path = os.path.join(DAILY_REPORT_DIR, f"{today_dash}_{mode}.md")
    with open(report_path, "w", encoding="utf-8") as f:
        f.write(md_text)

    summary = {
        "updated_at": now_kst,
        "mode": mode,
        "dry_run": dry_run,
        "evaluated_count": len(results),
        "promoted_count": len(promoted),
        "new_events_count": len(new_events),
        "top_signals": results[:10],
        "report_path": report_path,
    }
    save_json(LATEST_SIGNALS_PATH, summary)

    subject = f"[KR 지배구조 트래커] {today_dash} ({mode.upper()}) 평가 {len(results)}종목 · 승격 {len(promoted)}건"
    send_email_if_configured(subject, md_text, dry_run=dry_run)
    print(f"[DONE] mode={mode} evaluated={len(results)} promoted={len(promoted)} report={report_path}")
    return summary


def main():
    parser = argparse.ArgumentParser(description="KR Governance 3x Daily Tracker")
    parser.add_argument("--mode", choices=["pre", "mid", "close"], default="close")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    run(mode=args.mode, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
