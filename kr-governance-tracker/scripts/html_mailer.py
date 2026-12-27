#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
kr-governance-tracker 전용 인라인 HTML 리포트 렌더러 & 네이버 SMTP 발송기
- 네이버 메일은 외부 <style> 태그를 제거하므로 모든 서식을 인라인 CSS로 적용
- 1~5군 KPI 상단 요약 카드, 군집별 컬러 헤더 표, 네이버 금융 / DART 원문 하이퍼링크 포함
"""

import os
import re
import html
import smtplib
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

NAVER_FIN_BASE = "https://" + "finance.naver.com/item/main.naver?code="
DART_VIEW_BASE = "https://" + "dart.fss.or.kr/dsaf001/main.do?rcpNo="

TIER_COLORS = {
    "1군": "#1e3a8a",  # 진파랑
    "2군": "#0f766e",  # 청록
    "3군": "#5b21b6",  # 보라
    "4군": "#b45309",  # 주황갈색
    "5군": "#334155",  # 슬레이트
}


def _fmt_num(val, suffix="", decimals=2):
    if val is None or val == "" or str(val).upper() == "N/A":
        return "N/A"
    try:
        num = float(str(val).replace(",", ""))
        if decimals == 0:
            return f"{int(round(num)):,}{suffix}"
        return f"{num:,.{decimals}f}{suffix}"
    except (TypeError, ValueError):
        return f"{val}{suffix}" if suffix and not str(val).endswith(suffix) else str(val)


def _normalize_tier(raw_tier) -> str:
    s = str(raw_tier or "").strip()
    if s.endswith("군"):
        return s
    if s in ("1", "2", "3", "4", "5"):
        return f"{s}군"
    return s or "5군"


def build_governance_email_html(
    run_time_kst: str,
    stocks: list,
    promos: list,
    mode: str = "CLOSE",
) -> str:
    """
    1~5군 상장사 리스트(stocks)와 공시/승격 리스트(promos)를
    네이버 메일 호환 인라인 HTML 표 서식으로 변환합니다.
    """
    tiers = ["1군", "2군", "3군", "4군", "5군"]

    promo_map = {}
    for p in promos or []:
        code = str(p.get("code") or p.get("stock_code") or "").strip()
        if code:
            promo_map.setdefault(code, []).append(p)

    # 1. 상단 KPI 요약 카드
    kpi_tds = ""
    for t in tiers:
        cnt = sum(1 for s in (stocks or []) if _normalize_tier(s.get("tier")) == t)
        color = TIER_COLORS[t]
        kpi_tds += f"""
        <td style="background:{color}; color:#ffffff; padding:10px 6px; border-radius:6px; text-align:center; width:16%;">
            <div style="font-size:11px; opacity:0.95;">{t} 기업집단</div>
            <div style="font-size:17px; font-weight:bold; margin-top:3px;">{cnt}종목</div>
        </td>"""

    kpi_tds += f"""
    <td style="background:#b91c1c; color:#ffffff; padding:10px 6px; border-radius:6px; text-align:center; width:20%;">
        <div style="font-size:11px; opacity:0.95;">동적 승격/공시</div>
        <div style="font-size:17px; font-weight:bold; margin-top:3px;">{len(promos or [])}건</div>
    </td>"""

    # 2. 군집별 컬러 헤더 표
    sections_html = ""
    for idx, t in enumerate(tiers, start=1):
        t_stocks = [s for s in (stocks or []) if _normalize_tier(s.get("tier")) == t]
        t_stocks.sort(key=lambda x: float(x.get("total") or x.get("total_score") or 0), reverse=True)
        color = TIER_COLORS[t]

        if not t_stocks:
            rows_html = """
            <tr>
                <td colspan="6" style="padding:14px; border:1px solid #cbd5e1; text-align:center; color:#64748b; background:#f8fafc;">
                    당일 평가 대상 상장사 및 신규 공시 포착 내역 없음 (0종목)
                </td>
            </tr>"""
            note_html = f"{t} 기업집단 편입 상장사가 집계되면 자동으로 스코어링 표가 채워집니다."
        else:
            rows_html = ""
            top_pick = t_stocks[0]
            for rank, s in enumerate(t_stocks, start=1):
                code = str(s.get("code") or s.get("stock_code") or "").strip()
                name = html.escape(str(s.get("name") or s.get("corp_name") or code))
                group = html.escape(str(s.get("group") or s.get("conglomerate") or ""))
                naver_url = f"{NAVER_FIN_BASE}{code}" if code else "#"

                price = s.get("price") or s.get("close")
                per = s.get("per")
                pbr = s.get("pbr")
                div_y = s.get("div_yield") if s.get("div_yield") is not None else s.get("dividend_yield")

                val_s = s.get("val_score") if s.get("val_score") is not None else s.get("value_score")
                div_s = s.get("div_score") if s.get("div_score") is not None else s.get("dividend_score")
                gro_s = s.get("gro_score") if s.get("gro_score") is not None else s.get("growth_score")
                total = float(s.get("total") if s.get("total") is not None else (s.get("total_score") or 0))
                signal = str(s.get("signal") or "AVOID").upper()

                p_list = promo_map.get(code, [])
                if p_list:
                    dart_lines = []
                    from_t = _normalize_tier(p_list[0].get("from_tier") or t)
                    to_t = _normalize_tier(p_list[0].get("to_tier") or t)
                    move_txt = f"{from_t} → <b>{to_t}</b>"
                    for p in p_list:
                        reason = html.escape(str(p.get("reason") or p.get("report_nm") or "공시 포착"))
                        rno = str(p.get("rcp_no") or p.get("rcept_no") or "").strip()
                        if rno:
                            d_url = f"{DART_VIEW_BASE}{rno}"
                            dart_lines.append(
                                f'<a href="{d_url}" style="color:#0b57d0; text-decoration:none; font-weight:bold;">{reason}</a>'
                            )
                        else:
                            dart_lines.append(f"<b>{reason}</b>")
                    disc_html = "<br>".join(dart_lines)
                    row_bg = "#f0f7ff"
                else:
                    disc_html = '<span style="color:#64748b;">당일 특이 공시 없음</span>'
                    move_txt = f"{t} 유지"
                    row_bg = "#ffffff" if rank % 2 == 1 else "#f8fafc"

                if total >= 20:
                    grade_html = '<span style="color:#15803d; font-weight:bold;">[★ 최우선 매수검토]</span>'
                elif total >= 15:
                    grade_html = '<span style="color:#0b57d0; font-weight:bold;">[○ 유효 매수검토]</span>'
                else:
                    grade_html = '<span style="color:#64748b; font-weight:bold;">[▲ 저득점·관망]</span>'

                sig_color = "#b91c1c" if signal == "AVOID" else ("#15803d" if "BUY" in signal else "#0b57d0")
                rows_html += f"""
                <tr style="background:{row_bg};">
                    <td style="padding:8px; border:1px solid #cbd5e1; text-align:center; font-weight:bold;">{rank}</td>
                    <td style="padding:8px; border:1px solid #cbd5e1; white-space:nowrap;">
                        <span style="color:#475569; font-size:11px;">{group}</span><br>
                        <a href="{naver_url}" style="color:#0b57d0; text-decoration:none; font-weight:bold;">{name}({code})</a>
                    </td>
                    <td style="padding:8px; border:1px solid #cbd5e1; white-space:nowrap; font-size:12px;">
                        <b>{_fmt_num(price, '원', 0)}</b><br>
                        PER {_fmt_num(per, 'x')} · PBR {_fmt_num(pbr, 'x')}<br>
                        배당 {_fmt_num(div_y, '%')}
                    </td>
                    <td style="padding:8px; border:1px solid #cbd5e1; white-space:nowrap; font-size:12px;">
                        <b>{_fmt_num(total, '/30점', 1)}</b><br>
                        <span style="color:#475569;">가치 {_fmt_num(val_s, '', 1)} · 배당 {_fmt_num(div_s, '', 1)} · 성장 {_fmt_num(gro_s, '', 1)}</span><br>
                        {grade_html}
                    </td>
                    <td style="padding:8px; border:1px solid #cbd5e1; font-size:12px;">{disc_html}</td>
                    <td style="padding:8px; border:1px solid #cbd5e1; text-align:center; white-space:nowrap; font-size:12px;">
                        <span style="color:{sig_color}; font-weight:bold;">{html.escape(signal)}</span><br>
                        <span style="color:#334155;">{move_txt}</span>
                    </td>
                </tr>"""

            top_name = html.escape(str(top_pick.get("name") or top_pick.get("corp_name") or ""))
            top_code = str(top_pick.get("code") or top_pick.get("stock_code") or "")
            top_total = top_pick.get("total") if top_pick.get("total") is not None else top_pick.get("total_score")
            note_html = (
                f"{t} 최상위 종목은 <b>{top_name}({top_code})</b> "
                f"[{_fmt_num(top_total, '점', 1)} · PBR {_fmt_num(top_pick.get('pbr'), 'x')} · "
                f"배당 {_fmt_num(top_pick.get('div_yield'), '%')}]이며, "
                f"총점 15점 미만 종목은 저득점 관망(AVOID)으로 대응합니다."
            )

        sections_html += f"""
        <div style="margin-top:20px;">
            <div style="background:{color}; color:#ffffff; padding:8px 12px; border-radius:4px 4px 0 0; font-size:14px; font-weight:bold;">
                [표 {idx}] {t} 기업집단 상장사 현황 (총 {len(t_stocks)}종목)
            </div>
            <table style="border-collapse:collapse; width:100%; font-size:12.5px;">
                <thead>
                    <tr style="background:#f1f5f9; color:#0f172a;">
                        <th style="padding:7px; border:1px solid #cbd5e1; width:6%;">순위</th>
                        <th style="padding:7px; border:1px solid #cbd5e1; width:18%;">집단 · 종목명(네이버금융)</th>
                        <th style="padding:7px; border:1px solid #cbd5e1; width:20%;">현재가 · 밸류에이션</th>
                        <th style="padding:7px; border:1px solid #cbd5e1; width:21%;">종목점수 · 실행등급</th>
                        <th style="padding:7px; border:1px solid #cbd5e1;">DART 공시 및 포착 사유</th>
                        <th style="padding:7px; border:1px solid #cbd5e1; width:12%;">시그널 · 이동</th>
                    </tr>
                </thead>
                <tbody>{rows_html}</tbody>
            </table>
            <div style="padding:7px 10px; background:#f8fafc; border:1px solid #cbd5e1; border-top:none; border-left:3px solid {color}; font-size:12px; color:#334155;">
                <b>[{t} 점검 코멘트]</b> {note_html}
            </div>
        </div>"""

    return f"""<!DOCTYPE html>
<html lang="ko">
<head><meta charset="utf-8"></head>
<body style="margin:0; padding:12px; background:#ffffff;">
    <div style="font-family:'Malgun Gothic', Arial, sans-serif; max-width:1040px; margin:0 auto; color:#0f172a;">
        <h2 style="margin:0 0 6px 0; color:#0f172a; border-bottom:2px solid #0f172a; padding-bottom:8px;">
            [{html.escape(run_time_kst)} · {html.escape(mode)}] KR 1~5군 기업집단 지배구조 30점 가치평가 리포트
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


def _inline_md_to_html(text: str) -> str:
    esc = html.escape(text)
    esc = re.sub(
        r"\[([^\]]+)\]\((https?://[^\s)]+)\)",
        r'<a href="\2" style="color:#0b57d0;text-decoration:none;font-weight:bold;">\1</a>',
        esc,
    )
    esc = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", esc)
    esc = re.sub(
        r"`([^`]+)`",
        r'<code style="background:#f1f5f9;padding:1px 4px;border-radius:3px;font-size:12px;">\1</code>',
        esc,
    )
    esc = esc.replace("AVOID", '<span style="color:#b91c1c;font-weight:bold;">AVOID</span>')
    return esc


def markdown_to_naver_html(md_text: str) -> str:
    """기존 run_routine.py가 생성한 마크다운 문자열을 즉시 깨지지 않는 HTML 표로 변환하는 폴백 함수."""
    lines = md_text.splitlines()
    parts = [
        '<div style="font-family:\'Malgun Gothic\',Arial,sans-serif;max-width:1040px;margin:0 auto;color:#0f172a;font-size:13px;line-height:1.6;">'
    ]
    in_table = False
    row_idx = 0

    def close_table():
        nonlocal in_table, row_idx
        if in_table:
            parts.append("</tbody></table>")
            in_table = False
            row_idx = 0

    for line in lines:
        s = line.strip()
        if s.startswith("|") and s.endswith("|"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            if all(re.match(r"^:?-{2,}:?$", c) for c in cells):
                continue
            if not in_table:
                parts.append('<table style="border-collapse:collapse;width:100%;margin:10px 0;font-size:12.5px;"><thead><tr style="background:#1e3a8a;color:#ffffff;">')
                for c in cells:
                    parts.append(f'<th style="padding:7px 8px;border:1px solid #cbd5e1;text-align:left;">{_inline_md_to_html(c)}</th>')
                parts.append("</tr></thead><tbody>")
                in_table = True
                row_idx = 0
            else:
                bg = "#ffffff" if row_idx % 2 == 0 else "#f8fafc"
                parts.append(f'<tr style="background:{bg};">')
                for c in cells:
                    parts.append(f'<td style="padding:7px 8px;border:1px solid #cbd5e1;">{_inline_md_to_html(c)}</td>')
                parts.append("</tr>")
                row_idx += 1
            continue

        close_table()
        if not s:
            continue
        if s.startswith("# "):
            parts.append(f'<h2 style="border-bottom:2px solid #0f172a;padding-bottom:6px;margin:14px 0 8px;">{_inline_md_to_html(s[2:])}</h2>')
        elif s.startswith("## "):
            parts.append(f'<div style="background:#0f766e;color:#ffffff;padding:7px 12px;border-radius:4px;font-weight:bold;margin:16px 0 6px;">{_inline_md_to_html(s[3:])}</div>')
        elif s.startswith("### "):
            parts.append(f'<h3 style="color:#1e3a8a;margin:12px 0 4px;">{_inline_md_to_html(s[4:])}</h3>')
        elif s.startswith(("- ", "* ")):
            parts.append(f'<div style="margin:3px 0 3px 12px;">• {_inline_md_to_html(s[2:])}</div>')
        else:
            parts.append(f'<p style="margin:5px 0;">{_inline_md_to_html(s)}</p>')

    close_table()
    parts.append("</div>")
    return "\n".join(parts)


def send_naver_html_email(subject: str, plain_md: str, html_body: str, receiver: str = "") -> bool:
    """NAVER_EMAIL/NAVER_USER 및 NAVER_APP_PASS/NAVER_APP_PW 이중 키 매핑으로 안전 발송."""
    sender = (os.getenv("NAVER_EMAIL") or os.getenv("NAVER_USER") or "pakjuny@naver.com").strip()
    app_pw = (os.getenv("NAVER_APP_PASS") or os.getenv("NAVER_APP_PW") or "").strip()
    to_addr = (receiver or os.getenv("RECEIVER_EMAIL") or sender).strip()

    if not app_pw:
        print("[안내] NAVER_APP_PASS(또는 NAVER_APP_PW) 미설정으로 메일 발송을 생략합니다.")
        return False

    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = sender
    msg["To"] = to_addr
    msg.attach(MIMEText(plain_md, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    with smtplib.SMTP_SSL("smtp.naver.com", 465, timeout=25) as server:
        server.login(sender, app_pw)
        server.sendmail(sender, [to_addr], msg.as_string())
    print(f"✅ [네이버 HTML 메일 발송 완료] {sender} -> {to_addr}")
    return True
