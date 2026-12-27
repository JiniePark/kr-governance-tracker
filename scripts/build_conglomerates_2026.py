import csv
import json
import os
import re
from typing import Any, Dict

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(ROOT_DIR, "config", "rules.json")
INPUT_CSV = os.path.join(ROOT_DIR, "data", "annual", "ftc_102_source.csv")
OUTPUT_JSON = os.path.join(ROOT_DIR, "data", "annual", "conglomerates_2026.json")


def rank_to_tier(rank: int, rules: Dict[str, Any]) -> int:
    for tier_str, cfg in rules.get("clusters", {}).items():
        if int(cfg.get("rank_min", 999)) <= rank <= int(cfg.get("rank_max", -1)):
            return int(tier_str)
    if rank <= 10:
        return 1
    if rank <= 30:
        return 2
    if rank <= 60:
        return 3
    if rank <= 80:
        return 4
    return 5


def is_valid_listed_ticker(raw_ticker: str) -> bool:
    t = str(raw_ticker or "").strip().zfill(6)
    return bool(re.fullmatch(r"\d{6}", t)) and t != "000000"


def build_from_csv(csv_path: str = INPUT_CSV, out_path: str = OUTPUT_JSON) -> Dict[str, Any]:
    """
    입력 CSV 권장 컬럼:
      rank,group_id,group_name,ticker,name,owner_stake_pct
    예시:
      1,samsung,삼성,005930,삼성전자,20.0
      11,cj,CJ,001040,CJ,42.1
      31,group31,기업집단명,123456,계열상장사,35.2
    """
    if not os.path.exists(csv_path):
        raise FileNotFoundError(f"원본 CSV 파일이 없습니다: {csv_path}")

    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        rules = json.load(f)

    groups: Dict[str, Dict[str, Any]] = {}
    seen_tickers = set()
    skipped_unlisted = 0

    with open(csv_path, "r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            rank_raw = str(row.get("rank", "")).strip()
            if not rank_raw.isdigit():
                continue
            rank = int(rank_raw)
            if not (1 <= rank <= 102):
                continue

            raw_ticker = str(row.get("ticker", "")).strip()
            if not raw_ticker or not is_valid_listed_ticker(raw_ticker):
                skipped_unlisted += 1
                continue

            ticker = raw_ticker.zfill(6)
            if ticker in seen_tickers:
                continue
            seen_tickers.add(ticker)

            g_name = str(row.get("group_name", "")).strip()
            g_id = str(row.get("group_id") or g_name).strip().lower()
            tier = rank_to_tier(rank, rules)

            if g_id not in groups:
                groups[g_id] = {
                    "group_name": g_name,
                    "rank": rank,
                    "initial_tier": tier,
                    "listed_companies": [],
                }

            stake_raw = str(row.get("owner_stake_pct", "")).strip()
            try:
                stake = float(stake_raw) if stake_raw else None
            except ValueError:
                stake = None

            groups[g_id]["listed_companies"].append({
                "ticker": ticker,
                "name": str(row.get("name", "")).strip(),
                "owner_stake_pct": stake,
            })

    sorted_groups = dict(sorted(groups.items(), key=lambda kv: kv[1]["rank"]))

    payload = {
        "base_year": 2026,
        "total_groups_range": "1-102",
        "groups": sorted_groups,
    }
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    print(
        f"[OK] {out_path} 생성 완료 | "
        f"기업집단: {len(sorted_groups)}개 | 상장사: {len(seen_tickers)}종목 | 비상장/제외: {skipped_unlisted}건"
    )
    return payload


if __name__ == "__main__":
    build_from_csv()
