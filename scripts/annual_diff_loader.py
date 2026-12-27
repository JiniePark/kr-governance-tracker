import argparse
import json
import os
from typing import Dict, Any


def load_json(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def compute_annual_diff(prev_data: Dict[str, Any], curr_data: Dict[str, Any]) -> Dict[str, Any]:
    prev_groups = prev_data.get("groups", {})
    curr_groups = curr_data.get("groups", {})
    diff = {
        "prev_base_date": prev_data.get("base_date"),
        "curr_base_date": curr_data.get("base_date"),
        "added_groups": sorted(set(curr_groups.keys()) - set(prev_groups.keys())),
        "removed_groups": sorted(set(prev_groups.keys()) - set(curr_groups.keys())),
        "stake_changes": [],
    }

    for g_id in sorted(set(prev_groups.keys()) & set(curr_groups.keys())):
        pg = prev_groups[g_id]
        cg = curr_groups[g_id]
        p_map = {c["ticker"]: c for c in pg.get("listed_companies", [])}
        c_map = {c["ticker"]: c for c in cg.get("listed_companies", [])}
        for tkr in sorted(set(p_map.keys()) & set(c_map.keys())):
            old_s = float(p_map[tkr].get("owner_stake_pct") or 0.0)
            new_s = float(c_map[tkr].get("owner_stake_pct") or 0.0)
            if abs(new_s - old_s) >= 0.1:
                diff["stake_changes"].append({
                    "group": cg.get("group_name"),
                    "ticker": tkr,
                    "name": c_map[tkr].get("name"),
                    "old_owner_stake_pct": old_s,
                    "new_owner_stake_pct": new_s,
                    "delta_pct": round(new_s - old_s, 2),
                })
    return diff


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--prev", required=True)
    parser.add_argument("--curr", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    diff = compute_annual_diff(load_json(args.prev), load_json(args.curr))
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(diff, f, ensure_ascii=False, indent=2)
    print(f"Annual diff saved to {args.out}")


if __name__ == "__main__":
    main()
