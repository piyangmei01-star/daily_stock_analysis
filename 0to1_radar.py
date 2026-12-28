# -*- coding: utf-8 -*-
"""0→1 研究池 V1：基础池 + 题材标签（只读、独立、不推送、不交易）

边界
----
- 只读取 market_data.fetch_snapshot() 与 akshare 公开财务/概念板块接口；
  调用快照时临时屏蔽写 run_logs 与写缓存的副作用，不写生产库。
- 不改 A 的任何代码、评分、REPORT_DATE；不接 GitHub Actions / 微信 / 自动交易。
- 不计算“上涨概率”、不生成任何评分，仅做客观条件过滤与题材打标。

金额单位（输出 CSV 统一口径）
----------------------------
market_cap / amount / revenue：亿元；net_profit：万元；roe / debt_ratio / pct：%。
"""
import contextlib
import os
import time

import akshare as ak
import pandas as pd
import requests

import market_data as md

FINANCIAL_DATE = "20260930"          # 本脚本独立使用的财报报告期，不改 A 的 REPORT_DATE
REPORTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reports")

MARKET_CAP_MIN_YI, MARKET_CAP_MAX_YI = 30.0, 100.0
REVENUE_MIN_YI, REVENUE_MAX_YI = 5.0, 20.0
NET_PROFIT_MAX_WAN = 5000.0          # 净利润 < 5000 万（含亏损）
DEBT_RATIO_MAX_PCT = 60.0            # 资产负债率 < 60%

THEME_KEYWORDS = [
    "固态电池", "铜箔", "玻璃基板", "高频高速", "覆铜板",
    "玻纤", "低介电", "金刚石", "散热", "AI材料",
]

# 东财 clist 多 host：akshare 内置 host 偶发限流断连时用于等价降级，口径一致
EM_HOSTS = [
    "82.push2delay.eastmoney.com", "82.push2.eastmoney.com",
    "push2delay.eastmoney.com", "push2.eastmoney.com",
    "33.push2.eastmoney.com", "1.push2.eastmoney.com",
    "7.push2.eastmoney.com", "90.push2.eastmoney.com",
]
EM_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://quote.eastmoney.com/center/boardlist.html",
}
OUTPUT_COLS = [
    "date", "code", "name", "industry", "market_cap", "price", "pct",
    "amount", "revenue", "net_profit", "roe", "debt_ratio",
    "theme_tags", "theme_count", "has_theme",
]


@contextlib.contextmanager
def _read_only_snapshot():
    """禁用 fetch_snapshot 内部的日志库写入、缓存与交易日历文件写入，保持严格只读。"""
    orig_log, orig_save, orig_cal = md.hs.log_event, md.save_cache, md._trade_dates

    def _ro_trade_dates():
        cal = ak.tool_trade_date_hist_sina()
        return sorted(str(x)[:10] for x in cal.iloc[:, 0].tolist())

    md.hs.log_event = lambda *a, **k: None
    md.save_cache = lambda *a, **k: None
    md._trade_dates = _ro_trade_dates
    try:
        yield
    finally:
        md.hs.log_event, md.save_cache, md._trade_dates = orig_log, orig_save, orig_cal


def _to_num(series):
    return pd.to_numeric(series, errors="coerce")


def _em_clist_page(fs, fields, pn, pz=100):
    """东财 clist 单页，多 host 慢速退避重试；失败抛错，不返回残缺数据。"""
    last_err = None
    for i in range(len(EM_HOSTS) * 2):
        host = EM_HOSTS[i % len(EM_HOSTS)]
        try:
            r = requests.get(
                f"https://{host}/api/qt/clist/get",
                params={"pn": pn, "pz": pz, "po": 1, "np": 1, "fltt": 2,
                        "invt": 2, "fid": "f12", "fs": fs, "fields": fields},
                headers=EM_HEADERS, timeout=12,
            )
            data = (r.json() or {}).get("data")
            if data and data.get("diff"):
                diff = data["diff"]
                if isinstance(diff, dict):
                    diff = list(diff.values())
                return diff, int(data.get("total") or 0)
            last_err = "data为空"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
        time.sleep(1.0 + 0.4 * (i % 3))
    raise RuntimeError(f"东财 clist 全部 host 失败(fs={fs}, pn={pn}): {last_err}")


def _em_clist_all(fs, fields, max_pages=8):
    rows, total = [], 0
    for pn in range(1, max_pages + 1):
        diff, t = _em_clist_page(fs, fields, pn)
        total = t or total
        rows.extend(diff)
        if not diff or (total and len(rows) >= total):
            break
        time.sleep(1.2)
    return rows


def _fetch_concept_boards():
    """概念板块清单：优先 ak.stock_board_concept_name_em()，限流时降级东财同接口。"""
    try:
        df = ak.stock_board_concept_name_em()
        return df[["板块代码", "板块名称"]].copy(), "ak.stock_board_concept_name_em"
    except Exception as e:
        print(f"[warn] ak.stock_board_concept_name_em 失败({type(e).__name__})，降级东财同接口多host", flush=True)
        rows = _em_clist_all("m:90 t:3 f:!50", "f12,f14")
        df = pd.DataFrame(rows).rename(columns={"f12": "板块代码", "f14": "板块名称"})
        return df[["板块代码", "板块名称"]].copy(), "eastmoney_clist_fallback"


def _fetch_concept_cons(code):
    """板块成份：优先 ak.stock_board_concept_cons_em()，限流时降级东财同接口。"""
    try:
        df = ak.stock_board_concept_cons_em(symbol=code)
        return set(df["代码"].astype(str).str.zfill(6).tolist()), "ak.stock_board_concept_cons_em"
    except Exception as e:
        print(f"[warn] ak.stock_board_concept_cons_em({code}) 失败({type(e).__name__})，降级东财同接口多host", flush=True)
        rows = _em_clist_all(f"b:{code} f:!50", "f12")
        return {str(x["f12"]).zfill(6) for x in rows}, "eastmoney_clist_fallback"


def _matched_keywords(board_name):
    s = str(board_name).upper()
    return [kw for kw in THEME_KEYWORDS if kw.upper() in s]


def _build_theme_map(boards):
    """按关键词给股票打题材标签；标签=命中的关键词，去重，不评分。"""
    code_tags = {}
    used_sources = set()
    for _, row in boards.iterrows():
        kws = _matched_keywords(row["板块名称"])
        if not kws:
            continue
        codes, source = _fetch_concept_cons(str(row["板块代码"]))
        used_sources.add(source)
        for code in codes:
            cur = set(code_tags.get(code, []))
            cur.update(kws)
            code_tags[code] = sorted(cur, key=THEME_KEYWORDS.index)
    return code_tags, used_sources


def _fmt(df):
    out = df.copy()
    for col, nd in [("market_cap", 2), ("price", 2), ("pct", 2), ("amount", 2),
                    ("revenue", 2), ("net_profit", 2), ("roe", 2), ("debt_ratio", 2)]:
        out[col] = _to_num(out[col]).round(nd)
    return out[OUTPUT_COLS]


def main():
    os.makedirs(REPORTS_DIR, exist_ok=True)

    # 1) 全市场行情快照（只读调用）
    with _read_only_snapshot():
        snap, meta = md.fetch_snapshot()
    snap = snap[["code", "name", "price", "pct", "amount", "mktcap"]].copy()
    snap["code"] = snap["code"].astype(str).str.zfill(6)
    snap["market_cap"] = _to_num(snap["mktcap"]) / 1e8
    snap["amount"] = _to_num(snap["amount"]) / 1e8
    counts = {"全市场": len(snap)}
    print(f"[snapshot] source={meta['source']} data_date={meta['data_date']} rows={len(snap)}", flush=True)

    # 2) 市值 30~100 亿
    df = snap[(snap["market_cap"] >= MARKET_CAP_MIN_YI) &
              (snap["market_cap"] <= MARKET_CAP_MAX_YI)].copy()
    counts["市值过滤后(30~100亿)"] = len(df)

    # 3) 财务数据（固定报告期），缺财务/负债率单独记 missing
    yjbb = ak.stock_yjbb_em(date=FINANCIAL_DATE)
    yjbb = yjbb.rename(columns={
        "股票代码": "code", "营业总收入-营业总收入": "revenue_yuan",
        "净利润-净利润": "net_profit_yuan", "净资产收益率": "roe",
        "所处行业": "industry",
    })
    yjbb = yjbb[["code", "industry", "revenue_yuan", "net_profit_yuan", "roe"]].copy()
    yjbb["code"] = yjbb["code"].astype(str).str.zfill(6)
    yjbb = yjbb.drop_duplicates(subset=["code"], keep="first")

    zcfz = ak.stock_zcfz_em(date=FINANCIAL_DATE)
    zcfz = zcfz.rename(columns={"股票代码": "code", "资产负债率": "debt_ratio"})
    zcfz = zcfz[["code", "debt_ratio"]].copy()
    zcfz["code"] = zcfz["code"].astype(str).str.zfill(6)
    zcfz = zcfz.drop_duplicates(subset=["code"], keep="first")

    df = df.merge(yjbb, on="code", how="left").merge(zcfz, on="code", how="left")
    df["revenue"] = _to_num(df["revenue_yuan"]) / 1e8
    df["net_profit"] = _to_num(df["net_profit_yuan"]) / 1e4
    df["roe"] = _to_num(df["roe"])
    df["debt_ratio"] = _to_num(df["debt_ratio"])

    miss_rev = df["revenue"].isna() | df["net_profit"].isna()
    miss_debt = df["debt_ratio"].isna()
    missing = df[miss_rev | miss_debt].copy()
    missing["missing"] = [
        ";".join(x for x, flag in [("财务数据", f_flag), ("资产负债率", d_flag)] if flag)
        for f_flag, d_flag in zip(miss_rev.loc[missing.index], miss_debt.loc[missing.index])
    ]
    miss_cols = ["code", "name", "market_cap", "price", "pct", "amount",
                 "revenue", "net_profit", "roe", "debt_ratio", "missing"]
    missing_path = os.path.join(REPORTS_DIR, f"0to1_radar_missing_{meta['data_date'].replace('-', '')}.csv")
    missing[miss_cols].round(2).to_csv(missing_path, index=False, encoding="utf-8-sig")
    counts["missing(缺财务/负债率)"] = len(missing)

    df = df[~(miss_rev | miss_debt)].copy()

    # 4) 营收 5~20 亿、净利润 < 5000 万（含亏损）
    df = df[(df["revenue"] >= REVENUE_MIN_YI) & (df["revenue"] <= REVENUE_MAX_YI) &
            (df["net_profit"] < NET_PROFIT_MAX_WAN)].copy()
    counts["营收/利润后(营收5~20亿,净利润<5000万)"] = len(df)

    # 5) 资产负债率 < 60%
    df = df[df["debt_ratio"] < DEBT_RATIO_MAX_PCT].copy()
    counts["负债率后(<60%)"] = len(df)

    # 6) 排除 ST/退 => 基础池
    df = df[~df["name"].str.contains("ST|退", case=False, na=False)].copy()
    counts["基础池(排除ST/退)"] = len(df)

    # 7) 题材标签（题材接口不可用时如实记 0 标签，不伪造）
    try:
        boards, board_source = _fetch_concept_boards()
        hit_boards = boards[boards["板块名称"].apply(lambda x: bool(_matched_keywords(x)))].copy()
        print(f"[theme] board_source={board_source} 概念板块={len(boards)} 命中关键词板块={len(hit_boards)}", flush=True)
        code_tags, cons_sources = _build_theme_map(hit_boards)
        print(f"[theme] cons_source={sorted(cons_sources)} 命中股票数={len(code_tags)}", flush=True)
    except Exception as e:
        print(f"[error] 题材接口不可用，本次题材标签全为空（不伪造）: {type(e).__name__}: {e}", flush=True)
        code_tags = {}

    df["industry"] = df["industry"].fillna("")
    df["theme_tags"] = df["code"].map(lambda c: ";".join(code_tags.get(c, [])))
    df["theme_count"] = df["code"].map(lambda c: len(code_tags.get(c, [])))
    df["has_theme"] = df["theme_count"] > 0
    df["date"] = meta["data_date"]

    base = (_fmt(df)
            .sort_values(["theme_count", "market_cap"], ascending=[False, True])
            .reset_index(drop=True))
    theme = base[base["has_theme"]].reset_index(drop=True)
    counts["题材池(>=1题材标签)"] = len(theme)

    dtag = meta["data_date"].replace("-", "")
    base_path = os.path.join(REPORTS_DIR, f"0to1_radar_base_{dtag}.csv")
    theme_path = os.path.join(REPORTS_DIR, f"0to1_radar_theme_{dtag}.csv")
    latest_path = os.path.join(REPORTS_DIR, "0to1_radar_latest.csv")
    base.to_csv(base_path, index=False, encoding="utf-8-sig")
    theme.to_csv(theme_path, index=False, encoding="utf-8-sig")
    theme.to_csv(latest_path, index=False, encoding="utf-8-sig")

    print("\n===== 各层数量 =====", flush=True)
    for k, v in counts.items():
        print(f"{k}: {v}", flush=True)
    print("\n===== 输出文件 =====", flush=True)
    for p in [base_path, theme_path, latest_path, missing_path]:
        print(p, flush=True)
    print("\n===== 题材池前20行 =====", flush=True)
    print(theme.head(20).to_string(index=False), flush=True)


if __name__ == "__main__":
    main()
