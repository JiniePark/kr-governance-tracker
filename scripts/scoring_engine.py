import json
import math
from typing import Dict, Any, List, Tuple


def safe_float(val: Any) -> float | None:
    try:
        if val is None or val == "":
            return None
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return None
        return f
    except (ValueError, TypeError):
        return None


def score_stock_30(metrics: Dict[str, Any], rules: Dict[str, Any]) -> Dict[str, Any]:
    """
    가치(10점) + 배당(10점) + 성장(10점) = 30점 만점 정량 평가 및 무효화 게이트 판정.
    """
    cfg = rules["scoring_30"]
    per = safe_float(metrics.get("per"))
    pbr = safe_float(metrics.get("pbr"))
    dy = safe_float(metrics.get("div_yield_pct"))
    payout = safe_float(metrics.get("payout_ratio_pct"))
    roe = safe_float(metrics.get("roe_pct"))
    opm = safe_float(metrics.get("opm_pct"))
    debt = safe_float(metrics.get("debt_ratio_pct"))

    # 1. 가치 (10점 = PBR 4 + PER 4 + 재무안정성 2)
    s_pbr = 0.0
    if pbr is not None and pbr > 0:
        for row in cfg["pbr_thresholds"]:
            if pbr <= row["max"]:
                s_pbr = row["score"]
                break

    s_per = 0.0
    if per is not None and per > 0:
        for row in cfg["per_thresholds"]:
            if per <= row["max"]:
                s_per = row["score"]
                break

    debt_cfg = cfg["debt_ratio_bonus"]
    if debt is not None and debt <= debt_cfg["max_debt_pct"]:
        s_debt = debt_cfg["score"]
    elif debt is None or debt <= debt_cfg["mid_debt_pct"]:
        s_debt = debt_cfg["mid_score"]
    else:
        s_debt = 0.0

    val_score = round(min(cfg["value_max"], s_pbr + s_per + s_debt), 2)

    # 2. 배당 (10점 = 시가배당률 6 + 배당성향 지속가능성 4)
    s_dy = 0.0
    if dy is not None and dy > 0:
        for row in cfg["div_yield_thresholds"]:
            if dy >= row["min"]:
                s_dy = row["score"]
                break

    po_cfg = cfg["payout_ratio_sweet_spot"]
    if payout is not None and po_cfg["min"] <= payout <= po_cfg["max"]:
        s_po = po_cfg["score"]
    elif payout is not None and po_cfg["fallback_min"] <= payout <= po_cfg["fallback_max"]:
        s_po = po_cfg["fallback_score"]
    elif dy is not None and dy >= 3.0:
        s_po = 2.0
    else:
        s_po = 0.5 if (dy is not None and dy > 0) else 0.0

    div_score = round(min(cfg["dividend_max"], s_dy + s_po), 2)

    # 3. 성장 (10점 = ROE 5 + OPM 5)
    s_roe = 0.0
    if roe is not None:
        for row in cfg["roe_thresholds"]:
            if roe >= row["min"]:
                s_roe = row["score"]
                break

    s_opm = 0.0
    if opm is not None:
        for row in cfg["opm_thresholds"]:
            if opm >= row["min"]:
                s_opm = row["score"]
                break

    gro_score = round(min(cfg["growth_max"], s_roe + s_opm), 2)
    total_30 = round(val_score + div_score + gro_score, 2)

    # 무효화 게이트 및 액션 시그널
    flags: List[str] = []
    if rules.get("invalid_if_opm_negative", True) and opm is not None and opm < 0:
        flags.append("OPM_NEGATIVE")
    if debt is not None and debt > rules.get("invalid_if_debt_over_pct", 150.0):
        flags.append("HIGH_DEBT")
    if metrics.get("has_red_flag", False):
        flags.append("DART_RED_FLAG")

    th = rules["score_thresholds"]
    if flags:
        signal = "INVALIDATED_CAUTION"
    elif total_30 >= th["strong_buy"]:
        signal = "STRONG_BUY"
    elif total_30 >= th["accumulate"]:
        signal = "ACCUMULATE"
    elif total_30 >= th["watch"]:
        signal = "WATCH"
    else:
        signal = "AVOID"

    return {
        "value_10": val_score,
        "dividend_10": div_score,
        "growth_10": gro_score,
        "total_30": total_30,
        "signal": signal,
        "flags": flags,
    }


def classify_cluster_promotion(
    current_tier: int,
    disclosures: List[Dict[str, Any]],
    rules: Dict[str, Any]
) -> Tuple[int, List[str]]:
    """
    당일/최근 공시 제목 기반으로 1~5군 동적 승격을 판정합니다.
    (낮은 숫자 = 높은 감시 우선순위)
    """
    promo = rules["promotion_rules"]
    new_tier = int(current_tier)
    reasons: List[str] = []

    for d in disclosures:
        title = (d.get("report_nm") or "").strip()
        if any(k in title for k in promo["red_flag_keywords"]):
            new_tier = min(new_tier, 1)
            reasons.append(f"RED_FLAG:{title}")
        elif any(k in title for k in promo["tier1_keywords"]):
            new_tier = min(new_tier, 1)
            reasons.append(f"T1_CATALYST:{title}")
        elif any(k in title for k in promo["tier2_keywords"]):
            new_tier = min(new_tier, 2)
            reasons.append(f"T2_GOVERNANCE:{title}")
        elif any(k in title for k in promo["momentum_keywords"]):
            new_tier = min(new_tier, 4)
            reasons.append(f"T4_MOMENTUM:{title}")

    return new_tier, list(dict.fromkeys(reasons))
