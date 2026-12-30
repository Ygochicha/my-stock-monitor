import json
import math
import os
import re
import time
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests
import shioaji as sj
from FinMind.data import DataLoader

# ================= 環境變數 =================
SHIOAJI_API_KEY = os.environ.get("SHIOAJI_API_KEY", "")
SHIOAJI_SECRET_KEY = os.environ.get("SHIOAJI_SECRET_KEY", "")
FINMIND_TOKEN = os.environ.get("FINMIND_TOKEN", "")
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "")
EVENT_NAME = os.environ.get("EVENT_NAME", "schedule")
RUN_MODE = os.environ.get("RUN_MODE", "auto").strip().lower()  # auto / intraday / after_market

TW_TZ = timezone(timedelta(hours=8))
HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    )
}

STRATEGY_LABELS = {
    "weekly_trend": "週趨勢",
    "surge_week": "起漲週",
    "boss_type": "老闆型",
    "growth_10": "成長型",
    "foreign_stealth": "外資偷買",
    "turnover_new": "成值新上榜",
}


# ================= 共用小工具 =================
def to_float(val) -> float | None:
    if val is None:
        return None
    s = re.sub(r"<[^>]+>", "", str(val)).replace(",", "").replace("%", "").strip()
    if s in ("", "--", "-", "---", "N/A", "nan", "None", "除權息", "除息", "除權"):
        return None
    try:
        v = float(s)
        return None if (math.isnan(v) or math.isinf(v)) else v
    except ValueError:
        return None


def to_int(val) -> int:
    f = to_float(val)
    return int(round(f)) if f is not None else 0


def clean_num(val, ndigits: int = 2) -> float | None:
    if val is None:
        return None
    try:
        v = float(val)
        if math.isnan(v) or math.isinf(v):
            return None
        return round(v, ndigits)
    except (TypeError, ValueError):
        return None


def is_regular_stock(code: str) -> bool:
    """只保留純 4 碼台股普通股，排除 00 開頭 ETF 與 91 開頭 TDR 存託憑證"""
    c = str(code).strip()
    return (
        len(c) == 4
        and c.isdigit()
        and not c.startswith("00")
        and not c.startswith("91")
    )


def find_col(fields: list[str], includes: list[str], excludes: list[str] | None = None) -> int | None:
    excludes = excludes or []
    for i, f in enumerate(fields):
        name = str(f).strip()
        if all(k in name for k in includes) and not any(k in name for k in excludes):
            return i
    return None


def send_telegram(message: str, muted: bool = False) -> None:
    if muted:
        print("靜音模式開啟中，略過 Telegram 推播（網頁資料與紀錄照常更新）。")
        return
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print("缺少 Telegram 設定，略過發送通知。")
        return
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"

    chunks: list[str] = []
    cur = ""
    for line in message.split("\n"):
        if len(cur) + len(line) + 1 > 3800:
            chunks.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        chunks.append(cur)

    for idx, chunk in enumerate(chunks):
        payload = {"chat_id": TG_CHAT_ID, "text": chunk, "parse_mode": "HTML"}
        try:
            resp = requests.post(url, json=payload, timeout=15)
            resp.raise_for_status()
            print(f"Telegram 通知發送成功 ({idx + 1}/{len(chunks)})")
        except Exception as e:
            print(f"Telegram 通知發送失敗: {e}")


# ================= 讀寫 data.json =================
def default_data() -> dict:
    return {
        "portfolio": [],
        "watchlists": {
            "weekly_trend": [],
            "surge_week": [],
            "boss_type": [],
            "growth_10": [],
            "foreign_stealth": [],
            "turnover_new": [],
        },
        "stock_names": {},
        "settings": {"muted": False},
        "market_wind": {},
        "quotes": {},
        "watchlist_signals": {},
        "portfolio_status": {},
        "foreign_stealth_meta": {},
        "alerts_today": [],
        "state": {
            "date": "",
            "sent_alert_keys": [],
            "closing_done_date": "",
            "turnover_new_done_date": "",
            "foreign_stealth_done_date": "",
            "last_updated": "",
        },
    }


def load_data(path: str = "data.json") -> dict:
    if not os.path.exists(path):
        return default_data()
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)

    base = default_data()
    for k, v in base.items():
        if k not in data or not isinstance(data[k], type(v)):
            data[k] = v

    for wl_key in base["watchlists"]:
        data["watchlists"].setdefault(wl_key, [])
        data["watchlists"][wl_key] = [str(c).strip() for c in data["watchlists"][wl_key] if str(c).strip()]
    for st_key, st_val in base["state"].items():
        data["state"].setdefault(st_key, st_val)
    data["settings"].setdefault("muted", False)

    # 相容舊版純字串持股格式，統一轉成 dict 物件
    normalized_portfolio = []
    for idx, item in enumerate(data["portfolio"]):
        if isinstance(item, str):
            code = item.strip()
            if code:
                normalized_portfolio.append(
                    {
                        "id": f"{code}_{idx}",
                        "code": code,
                        "avg_cost": 0.0,
                        "shares": 0,
                        "strategy": "weekly_trend",
                        "buy_date": "",
                        "half_year_entry": False,
                        "tranche_count": 1,
                        "last_buy_price": 0.0,
                        "notified_keys": [],
                    }
                )
        elif isinstance(item, dict) and item.get("code"):
            code = str(item["code"]).strip()
            avg_cost = to_float(item.get("avg_cost")) or 0.0
            last_bp = to_float(item.get("last_buy_price"))
            normalized_portfolio.append(
                {
                    "id": str(item.get("id") or f"{code}_{item.get('strategy', 'weekly_trend')}_{idx}"),
                    "code": code,
                    "avg_cost": avg_cost,
                    "shares": max(0, to_int(item.get("shares"))),
                    "strategy": str(item.get("strategy") or "weekly_trend"),
                    "buy_date": str(item.get("buy_date") or "").strip(),
                    "half_year_entry": bool(item.get("half_year_entry", False)),
                    "tranche_count": max(1, min(10, to_int(item.get("tranche_count") or 1))),
                    "last_buy_price": last_bp if (last_bp is not None and last_bp > 0) else avg_cost,
                    "notified_keys": list(item.get("notified_keys") or []),
                }
            )
    data["portfolio"] = normalized_portfolio
    return data


def save_data(data: dict, path: str = "data.json") -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, allow_nan=False)


# ================= 官方 API：MIS / 收盤報表 / 三大法人 =================
def fetch_twse_mis_indices() -> dict[str, dict]:
    """用證交所 MIS 抓取即時加權(tse_t00.tw)與櫃買(otc_o00.tw)指數及交易日"""
    url = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch=tse_t00.tw|otc_o00.tw&json=1"
    for attempt in range(2):
        try:
            r = requests.get(url, headers=HTTP_HEADERS, timeout=12)
            js = r.json()
            out: dict[str, dict] = {}
            for row in js.get("msgArray", []):
                ch = str(row.get("ch", ""))
                key = "tse" if "t00" in ch else ("otc" if "o00" in ch else "")
                if not key:
                    continue
                out[key] = {
                    "price": to_float(row.get("z")),
                    "prev_close": to_float(row.get("y")),
                    "date": str(row.get("d", "")).strip(),  # YYYYMMDD
                    "time": str(row.get("t", "")).strip(),
                }
            if out:
                return out
        except Exception as e:
            print(f"TWSE MIS 即時指數抓取失敗 (第 {attempt + 1} 次): {e}")
            time.sleep(1.0)
    return {}


def fetch_daily_quotes_official(dt: datetime) -> dict[str, dict]:
    """抓取指定日期上市(TWSE)＋上櫃(TPEx)純 4 碼普通股官方收盤資料"""
    stocks: dict[str, dict] = {}

    # 1. 上市 TWSE MI_INDEX
    date_twse = dt.strftime("%Y%m%d")
    twse_url = (
        f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
        f"?date={date_twse}&type=ALLBUT0999&response=json"
    )
    try:
        r = requests.get(twse_url, headers=HTTP_HEADERS, timeout=15)
        js = r.json()
        if js.get("stat") == "OK":
            for tbl in js.get("tables", []):
                if "每日收盤行情" in tbl.get("title", ""):
                    fields = tbl.get("fields", [])
                    i_code = find_col(fields, ["證券代號"])
                    i_name = find_col(fields, ["證券名稱"])
                    i_vol = find_col(fields, ["成交股數"])
                    i_amt = find_col(fields, ["成交金額"])
                    i_open = find_col(fields, ["開盤價"])
                    i_high = find_col(fields, ["最高價"])
                    i_low = find_col(fields, ["最低價"])
                    i_close = find_col(fields, ["收盤價"])

                    i_code = 0 if i_code is None else i_code
                    i_name = 1 if i_name is None else i_name
                    i_vol = 2 if i_vol is None else i_vol
                    i_amt = 4 if i_amt is None else i_amt
                    i_open = 5 if i_open is None else i_open
                    i_high = 6 if i_high is None else i_high
                    i_low = 7 if i_low is None else i_low
                    i_close = 8 if i_close is None else i_close
                    max_idx = max(i_code, i_name, i_vol, i_amt, i_open, i_high, i_low, i_close)

                    for row in tbl.get("data", []):
                        if len(row) <= max_idx:
                            continue
                        code = str(row[i_code]).strip()
                        if not is_regular_stock(code):
                            continue
                        close = to_float(row[i_close])
                        amt = to_int(row[i_amt])
                        if close is None or close <= 0 or amt <= 0:
                            continue
                        stocks[code] = {
                            "code": code,
                            "name": str(row[i_name]).strip(),
                            "market": "TSE",
                            "close": close,
                            "open": to_float(row[i_open]) or close,
                            "high": to_float(row[i_high]) or close,
                            "low": to_float(row[i_low]) or close,
                            "volume_shares": to_int(row[i_vol]),
                            "amount": amt,
                        }
                    break
    except Exception as e:
        print(f"TWSE MI_INDEX {date_twse} 抓取失敗: {e}")

    # 2. 上櫃 TPEx dailyQuotes
    roc_year = dt.year - 1911
    date_tpex = f"{roc_year}/{dt.strftime('%m/%d')}"
    tpex_url = (
        f"https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes"
        f"?date={date_tpex}&response=json"
    )
    try:
        r = requests.get(tpex_url, headers=HTTP_HEADERS, timeout=15)
        js = r.json()
        tables = js.get("tables", [])
        if tables and tables[0].get("data"):
            tbl = tables[0]
            fields = tbl.get("fields", [])
            i_code = find_col(fields, ["代號"])
            i_name = find_col(fields, ["名稱"])
            i_close = find_col(fields, ["收盤"])
            i_open = find_col(fields, ["開盤"])
            i_high = find_col(fields, ["最高"])
            i_low = find_col(fields, ["最低"])
            i_vol = find_col(fields, ["成交股數"])
            i_amt = find_col(fields, ["成交金額"])

            i_code = 0 if i_code is None else i_code
            i_name = 1 if i_name is None else i_name
            i_close = 2 if i_close is None else i_close
            i_open = 4 if i_open is None else i_open
            i_high = 5 if i_high is None else i_high
            i_low = 6 if i_low is None else i_low
            i_vol = 8 if i_vol is None else i_vol
            i_amt = 9 if i_amt is None else i_amt
            max_idx = max(i_code, i_name, i_vol, i_amt, i_open, i_high, i_low, i_close)

            for row in tbl.get("data", []):
                if len(row) <= max_idx:
                    continue
                code = str(row[i_code]).strip()
                if not is_regular_stock(code):
                    continue
                close = to_float(row[i_close])
                amt = to_int(row[i_amt])
                if close is None or close <= 0 or amt <= 0:
                    continue
                stocks[code] = {
                    "code": code,
                    "name": str(row[i_name]).strip(),
                    "market": "OTC",
                    "close": close,
                    "open": to_float(row[i_open]) or close,
                    "high": to_float(row[i_high]) or close,
                    "low": to_float(row[i_low]) or close,
                    "volume_shares": to_int(row[i_vol]),
                    "amount": amt,
                }
    except Exception as e:
        print(f"TPEx dailyQuotes {date_tpex} 抓取失敗: {e}")

    return stocks


def _parse_insti_rows(fields: list[str], rows: list[list], market: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    if not fields or not rows:
        return out

    i_code = find_col(fields, ["代號"])
    i_code = 0 if i_code is None else i_code

    if market == "TSE":
        i_f_total = find_col(fields, ["外陸資買賣超股數"], ["不含"])
        f_cols = [i_f_total] if i_f_total is not None else [
            idx for idx in [
                find_col(fields, ["外陸資買賣超股數", "不含"]),
                find_col(fields, ["外資自營商買賣超股數"]),
            ] if idx is not None
        ]
        if not f_cols:
            alt = find_col(fields, ["外資", "買賣超"], ["自營商"])
            if alt is not None:
                f_cols = [alt]
    else:
        i_f_total = find_col(fields, ["外資及陸資", "買賣超"], ["不含", "自營商"])
        f_cols = [i_f_total] if i_f_total is not None else [
            idx for idx in [
                find_col(fields, ["外資", "不含", "買賣超"]),
                find_col(fields, ["外資自營商", "買賣超"]),
            ] if idx is not None
        ]

    i_trust = find_col(fields, ["投信", "買賣超"])
    if not f_cols and i_trust is None:
        print(f"{market} 三大法人欄位解析異常: {fields}")
        return out

    for row in rows:
        if len(row) <= i_code:
            continue
        code = str(row[i_code]).strip()
        if not is_regular_stock(code):
            continue
        f_net = sum(to_int(row[idx]) for idx in f_cols if idx < len(row))
        t_net = to_int(row[i_trust]) if (i_trust is not None and i_trust < len(row)) else 0
        out[code] = {"foreign_net": f_net, "trust_net": t_net}
    return out


def fetch_institutional_official(dt: datetime) -> dict[str, dict]:
    """抓取指定日期上市(T86)＋上櫃(TPEx)法人買賣超股數"""
    insti: dict[str, dict] = {}

    date_twse = dt.strftime("%Y%m%d")
    t86_url = f"https://www.twse.com.tw/rwd/zh/fund/T86?date={date_twse}&selectType=ALLBUT0999&response=json"
    try:
        r = requests.get(t86_url, headers=HTTP_HEADERS, timeout=15)
        js = r.json()
        if js.get("stat") == "OK":
            parsed = _parse_insti_rows(js.get("fields", []), js.get("data", []), "TSE")
            insti.update(parsed)
            print(f"TWSE T86 {date_twse} 成功取得 {len(parsed)} 檔")
    except Exception as e:
        print(f"TWSE T86 {date_twse} 抓取失敗: {e}")

    roc_year = dt.year - 1911
    date_tpex = f"{roc_year}/{dt.strftime('%m/%d')}"
    tpex_urls = [
        f"https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?type=Daily&sect=EW&date={date_tpex}&response=json",
        f"https://www.tpex.org.tw/web/stock/3insti/daily_trade/3itrade_hedge_result.php?l=zh-tw&se=EW&t=D&d={date_tpex}&o=json",
    ]
    for url in tpex_urls:
        try:
            r = requests.get(url, headers=HTTP_HEADERS, timeout=15)
            js = r.json()
            tables = js.get("tables", [])
            if tables and tables[0].get("data"):
                parsed = _parse_insti_rows(tables[0].get("fields", []), tables[0].get("data", []), "OTC")
                if parsed:
                    insti.update(parsed)
                    print(f"TPEx 三大法人 {date_tpex} 成功取得 {len(parsed)} 檔")
                    break
            elif js.get("aaData"):
                count = 0
                for row in js["aaData"]:
                    code = str(row[0]).strip()
                    if not is_regular_stock(code) or len(row) < 11:
                        continue
                    f_net = to_int(row[4]) + to_int(row[7])
                    t_net = to_int(row[10])
                    insti[code] = {"foreign_net": f_net, "trust_net": t_net}
                    count += 1
                if count:
                    print(f"TPEx 三大法人(舊版) {date_tpex} 成功取得 {count} 檔")
                    break
        except Exception as e:
            print(f"TPEx 三大法人抓取嘗試失敗 ({url[:48]}...): {e}")

    return insti


# ================= 技術指標與歷史日 K（FinMind 單股） =================
def get_finmind_loader() -> DataLoader | None:
    if not FINMIND_TOKEN:
        print("缺少 FINMIND_TOKEN，無法查詢單股歷史日線。")
        return None
    try:
        dl = DataLoader()
        dl.login_by_token(api_token=FINMIND_TOKEN)
        return dl
    except Exception as e:
        print(f"FinMind 登入失敗: {e}")
        return None


def fetch_finmind_history(dl: DataLoader | None, stock_id: str, days: int = 430) -> pd.DataFrame:
    if dl is None:
        return pd.DataFrame()
    try:
        start_date = (datetime.now(TW_TZ) - timedelta(days=days)).strftime("%Y-%m-%d")
        df = dl.taiwan_stock_daily(stock_id=stock_id, start_date=start_date)
        time.sleep(0.25)
        if df is None or df.empty or "close" not in df.columns:
            return pd.DataFrame()
        df = df.copy()
        df["date_str"] = df["date"].astype(str).str[:10]
        df["date"] = pd.to_datetime(df["date_str"])
        for col in ["open", "max", "min", "close", "Trading_money", "Trading_Volume"]:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
        df = df.dropna(subset=["close"])
        df = df[df["close"] > 0]
        return df.sort_values("date").drop_duplicates(subset=["date_str"], keep="last").reset_index(drop=True)
    except Exception as e:
        print(f"FinMind 查詢 {stock_id} 歷史日線失敗: {e}")
        return pd.DataFrame()


def fetch_twse_index_fallback(months: int = 5) -> pd.DataFrame:
    """加權指數備援：證交所官方 FMTQIK 月報表"""
    now_tw = datetime.now(TW_TZ)
    rows = []
    seen_ym = set()
    for m_off in range(months):
        dt = (now_tw.replace(day=15) - timedelta(days=30 * m_off)).replace(day=1)
        ym = dt.strftime("%Y%m%d")
        if ym in seen_ym:
            continue
        seen_ym.add(ym)
        url = f"https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?date={ym}&response=json"
        try:
            r = requests.get(url, headers=HTTP_HEADERS, timeout=12)
            js = r.json()
            if js.get("stat") == "OK":
                for row in js.get("data", []):
                    parts = str(row[0]).strip().split("/")
                    if len(parts) == 3:
                        y = int(parts[0]) + 1911
                        d_str = f"{y:04d}-{int(parts[1]):02d}-{int(parts[2]):02d}"
                        close = to_float(row[4])
                        if close and close > 0:
                            rows.append({"date_str": d_str, "close": close})
            time.sleep(0.25)
        except Exception as e:
            print(f"TWSE FMTQIK {ym} 抓取失敗: {e}")
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    df["date"] = pd.to_datetime(df["date_str"])
    return df.sort_values("date").drop_duplicates(subset=["date_str"], keep="last").reset_index(drop=True)


def fetch_finmind_insti_single(dl: DataLoader | None, stock_id: str, target_date_str: str) -> dict | None:
    if dl is None:
        return None
    try:
        df = dl.taiwan_stock_institutional_investors(
            stock_id=stock_id, start_date=target_date_str, end_date=target_date_str
        )
        time.sleep(0.25)
        if df is None or df.empty:
            return None
        f_net = 0
        t_net = 0
        for _, r in df.iterrows():
            name = str(r.get("name", ""))
            net = to_int(r.get("buy")) - to_int(r.get("sell"))
            if "Foreign" in name:
                f_net += net
            elif "Investment_Trust" in name:
                t_net += net
        return {"foreign_net": f_net, "trust_net": t_net}
    except Exception as e:
        print(f"FinMind 查詢 {stock_id} 法人失敗: {e}")
        return None


def merge_live_bar(
    df: pd.DataFrame,
    date_str: str,
    close: float | None,
    open_p: float | None = None,
    high_p: float | None = None,
    low_p: float | None = None,
    amount: float | int = 0,
) -> pd.DataFrame:
    if close is None or close <= 0:
        return df
    o = open_p if (open_p and open_p > 0) else close
    h = high_p if (high_p and high_p > 0) else max(o, close)
    l = low_p if (low_p and low_p > 0) else min(o, close)

    new_row = pd.DataFrame(
        [
            {
                "date_str": date_str,
                "date": pd.to_datetime(date_str),
                "open": o,
                "max": h,
                "min": l,
                "close": close,
                "Trading_money": float(amount or 0),
            }
        ]
    )
    if df is None or df.empty:
        return new_row
    out = df[df["date_str"] != date_str].copy()
    out = pd.concat([out, new_row], ignore_index=True)
    return out.sort_values("date").reset_index(drop=True)


def calc_macd_hist(close_series: pd.Series) -> pd.Series:
    ema12 = close_series.ewm(span=12, adjust=False).mean()
    ema26 = close_series.ewm(span=26, adjust=False).mean()
    dif = ema12 - ema26
    dea = dif.ewm(span=9, adjust=False).mean()
    return dif - dea


def compute_market_wind_one(df: pd.DataFrame, label: str) -> dict:
    """當日風度四象限＋較昨強弱（單一基準：MACD 柱狀體差值）＋20MA 乖離循環"""
    if df.empty or len(df) < 25:
        return {
            "label": label,
            "wind": "資料不足",
            "cycle": "資料不足",
            "bias_pct": None,
            "delta_dir": "flat",
            "delta_text": "─ 資料不足",
            "close": None,
            "ma20": None,
            "macd_hist": None,
            "date": "",
        }
    close_s = df["close"].astype(float)
    ma20_s = close_s.rolling(20).mean()
    hist_s = calc_macd_hist(close_s)

    c_today = float(close_s.iloc[-1])
    ma20_today = float(ma20_s.iloc[-1])
    hist_today = float(hist_s.iloc[-1])
    hist_prev = float(hist_s.iloc[-2])

    bias_pct = (c_today - ma20_today) / ma20_today * 100.0 if ma20_today > 0 else 0.0

    if c_today >= ma20_today:
        wind = "強風" if hist_today > hist_prev else "亂流"
    else:
        wind = "陣風" if hist_today > hist_prev else "無風"

    if bias_pct > 2.0:
        cycle = "強風循環"
    elif bias_pct < -2.0:
        cycle = "無風循環"
    else:
        cycle = "交界循環"

    diff = hist_today - hist_prev
    if diff > 1e-6:
        delta_dir, delta_text = "up", "▲ 較昨轉強"
    elif diff < -1e-6:
        delta_dir, delta_text = "down", "▼ 較昨轉弱"
    else:
        delta_dir, delta_text = "flat", "─ 持平"

    return {
        "label": label,
        "wind": wind,
        "cycle": cycle,
        "bias_pct": clean_num(bias_pct, 2),
        "delta_dir": delta_dir,
        "delta_text": delta_text,
        "close": clean_num(c_today, 2),
        "ma20": clean_num(ma20_today, 2),
        "macd_hist": clean_num(hist_today, 2),
        "date": str(df["date_str"].iloc[-1]),
    }


def compute_market_wind(
    api: sj.Shioaji | None,
    dl: DataLoader | None,
    mis_idx: dict[str, dict],
    now_tw: datetime,
) -> dict:
    live_prices = {"tse": None, "otc": None, "tse_date": "", "otc_date": ""}

    if api is not None:
        try:
            tse_c = getattr(getattr(api.Contracts.Indexs, "TSE", None), "TSE001", None)
            otc_c = getattr(getattr(api.Contracts.Indexs, "OTC", None), "OTC101", None)
            clist = [c for c in [tse_c, otc_c] if c is not None]
            if clist:
                snaps = api.snapshots(clist)
                for s in snaps:
                    val = to_float(getattr(s, "close", None))
                    if val and val > 0:
                        if s.code in ("001", "IX0001", "TSE001"):
                            live_prices["tse"] = val
                        elif s.code in ("101", "IX0043", "OTC101"):
                            live_prices["otc"] = val
        except Exception as e:
            print(f"Shioaji 指數快照讀取略過: {e}")

    for k in ("tse", "otc"):
        m = mis_idx.get(k, {})
        d_raw = m.get("date", "")
        if len(d_raw) == 8:
            live_prices[f"{k}_date"] = f"{d_raw[:4]}-{d_raw[4:6]}-{d_raw[6:8]}"
        if live_prices[k] is None and m.get("price"):
            live_prices[k] = m["price"]

    tse_df = fetch_finmind_history(dl, "TAIEX", days=180)
    if tse_df.empty or len(tse_df) < 25:
        print("FinMind TAIEX 資料不足，改用證交所 FMTQIK。")
        tse_df = fetch_twse_index_fallback(months=5)

    otc_df = fetch_finmind_history(dl, "TPEx", days=180)

    today_str = now_tw.strftime("%Y-%m-%d")
    if live_prices["tse"] and (live_prices["tse_date"] == today_str or live_prices["tse_date"]):
        bar_date = live_prices["tse_date"] or today_str
        tse_df = merge_live_bar(tse_df, bar_date, live_prices["tse"])
    if live_prices["otc"] and (live_prices["otc_date"] == today_str or live_prices["otc_date"]):
        bar_date = live_prices["otc_date"] or today_str
        otc_df = merge_live_bar(otc_df, bar_date, live_prices["otc"])

    return {
        "tse": compute_market_wind_one(tse_df, "加權"),
        "otc": compute_market_wind_one(otc_df, "櫃買"),
        "updated_at": now_tw.strftime("%Y-%m-%d %H:%M"),
    }


def compute_stock_indicators(df: pd.DataFrame) -> dict:
    out: dict = {
        "has_history": False,
        "ma5": None, "ma10": None, "ma20": None, "ma20_prev": None,
        "ma60": None, "ma120": None, "ema60": None,
        "prev_close_hist": None,
        "week_hist": None, "prev_week_hist": None,
        "prev_week_close": None,
        "month_hist": None, "prev_month_hist": None,
        "position_pct": None, "dist_ema60": None,
        "ma60_series": None, "ma120_series": None,
    }
    if df is None or df.empty:
        return out

    close_s = df["close"].astype(float)
    out["has_history"] = True
    if len(close_s) >= 2:
        out["prev_close_hist"] = float(close_s.iloc[-2])

    ma5 = close_s.rolling(5).mean()
    ma10 = close_s.rolling(10).mean()
    ma20 = close_s.rolling(20).mean()
    ma60 = close_s.rolling(60).mean()
    ma120 = close_s.rolling(120).mean()
    ema60 = close_s.ewm(span=60, adjust=False).mean()

    if pd.notna(ma5.iloc[-1]):
        out["ma5"] = float(ma5.iloc[-1])
    if pd.notna(ma10.iloc[-1]):
        out["ma10"] = float(ma10.iloc[-1])
    if pd.notna(ma20.iloc[-1]):
        out["ma20"] = float(ma20.iloc[-1])
    if len(ma20) >= 2 and pd.notna(ma20.iloc[-2]):
        out["ma20_prev"] = float(ma20.iloc[-2])
    if pd.notna(ma60.iloc[-1]):
        out["ma60"] = float(ma60.iloc[-1])
    if pd.notna(ma120.iloc[-1]):
        out["ma120"] = float(ma120.iloc[-1])
    if pd.notna(ema60.iloc[-1]) and float(ema60.iloc[-1]) > 0:
        out["ema60"] = float(ema60.iloc[-1])
        out["dist_ema60"] = (float(close_s.iloc[-1]) - float(ema60.iloc[-1])) / float(ema60.iloc[-1]) * 100.0

    out["ma60_series"] = ma60
    out["ma120_series"] = ma120

    # 週 K（週五為結算週期）
    w_close = df.groupby(df["date"].dt.to_period("W-FRI"))["close"].last().dropna()
    if len(w_close) >= 2:
        out["prev_week_close"] = float(w_close.iloc[-2])
        w_hist = calc_macd_hist(w_close.astype(float))
        out["week_hist"] = float(w_hist.iloc[-1])
        out["prev_week_hist"] = float(w_hist.iloc[-2])

    # 月 K
    m_close = df.groupby(df["date"].dt.to_period("M"))["close"].last().dropna()
    if len(m_close) >= 2:
        m_hist = calc_macd_hist(m_close.astype(float))
        out["month_hist"] = float(m_hist.iloc[-1])
        out["prev_month_hist"] = float(m_hist.iloc[-2])

    # 近一年高低點位階（約 250 個交易日）
    sub = df.tail(250)
    if "max" in sub.columns and "min" in sub.columns:
        hi = pd.to_numeric(sub["max"], errors="coerce").max()
        lo = pd.to_numeric(sub["min"], errors="coerce").min()
        c_now = float(close_s.iloc[-1])
        if pd.notna(hi) and pd.notna(lo) and hi > lo:
            out["position_pct"] = (c_now - float(lo)) / (float(hi) - float(lo)) * 100.0

    return out


def count_consecutive_below_ma(df: pd.DataFrame, ma_series: pd.Series | None, buy_date_str: str) -> int:
    """從買入日『之後』起算連續收盤低於均線的交易日數（中間站回任一天即歸零）"""
    if df is None or df.empty or ma_series is None:
        return 0
    tmp = pd.DataFrame({"date_str": df["date_str"], "close": df["close"], "ma": ma_series}).dropna(subset=["ma"])
    if buy_date_str and re.match(r"^\d{4}-\d{2}-\d{2}$", buy_date_str):
        tmp = tmp[tmp["date_str"] > buy_date_str]
    if tmp.empty:
        return 0
    cnt = 0
    for _, row in tmp.iloc[::-1].iterrows():
        if float(row["close"]) < float(row["ma"]):
            cnt += 1
        else:
            break
    return cnt


def touched_ma(day_low: float, price: float, ma: float | None, tol: float = 0.005) -> bool:
    """盤中低點觸及均線 ±0.5%，且現價守在均線 -0.5% 以上（防長黑接刀）"""
    if ma is None or ma <= 0:
        return False
    eff_low = min(day_low, price)
    return eff_low <= ma * (1 + tol) and price >= ma * (1 - tol)


# ================= 選股 1：成值新上榜（每日早上 10:00 覆蓋一次） =================
def find_turnover_new_top50(api: sj.Shioaji, now_tw: datetime) -> list[str] | None:
    try:
        try:
            scanners = api.scanners(scanner_type=sj.ScannerType.AmountRank, count=200)
        except Exception:
            scanners = api.scanners(scanner_type=sj.ScannerType.AmountRank, count=150)

        today_list = [str(s.code) for s in scanners if is_regular_stock(s.code)][:50]
        today_top50 = set(today_list)
        if len(today_top50) < 10:
            print(f"Shioaji 當日成交值排行異常（濾完只剩 {len(today_top50)} 檔），略過比對。")
            return None

        prev_5_dates: list[str] = []
        prev_5_top50: set[str] = set()
        offset = 1
        while len(prev_5_dates) < 5 and offset <= 20:
            check_dt = now_tw - timedelta(days=offset)
            offset += 1
            if check_dt.weekday() >= 5:
                continue
            day_stocks = fetch_daily_quotes_official(check_dt)
            time.sleep(0.35)
            if len(day_stocks) >= 100:
                top50 = sorted(day_stocks.values(), key=lambda x: x["amount"], reverse=True)[:50]
                prev_5_dates.append(check_dt.strftime("%Y-%m-%d"))
                prev_5_top50.update(s["code"] for s in top50)

        if len(prev_5_dates) < 5:
            print(f"過去已收盤交易日不足 5 天（只抓到 {len(prev_5_dates)} 天），略過比對。")
            return None

        new_entries = sorted(today_top50 - prev_5_top50)
        print(
            f"成值新上榜完成 | 基準日: {prev_5_dates} | "
            f"今日前50純普通股: {len(today_top50)} 檔 | 新上榜: {len(new_entries)} 檔 -> {new_entries}"
        )
        return new_entries
    except Exception as e:
        print(f"篩選成值新上榜失敗（不影響其他報價）: {e}")
        return None


# ================= 選股 2：外資偷買（每日 18:00 累積制） =================
def run_foreign_stealth_screen(
    data: dict,
    dl: DataLoader | None,
    now_tw: datetime,
    is_manual: bool,
) -> tuple[bool, list[dict], dict[str, dict]]:
    """
    條件：
    1. 官方收盤成交值排行第 50～150 名（純 4 碼，排除 00 與 91）
    2. 法人鎖碼比 = (外資+投信買賣超股數 × 收盤價) ÷ 成交值 × 100% > 1.2%
    3. 近一年高低點位階 25%～65%
    4. 距 EMA60 介於 -3% ～ +10%
    採累積制寫入 watchlists['foreign_stealth']
    """
    target_dt = None
    day_stocks: dict[str, dict] = {}
    insti_map: dict[str, dict] = {}

    max_offset = 7 if is_manual else 0
    for offset in range(max_offset + 1):
        check_dt = now_tw - timedelta(days=offset)
        if check_dt.weekday() >= 5:
            continue
        stocks = fetch_daily_quotes_official(check_dt)
        if len(stocks) < 200:
            continue
        insti = fetch_institutional_official(check_dt)
        if len(insti) < 100:
            print(f"{check_dt.strftime('%Y-%m-%d')} 官方三大法人數據尚未完全公布。")
            if not is_manual:
                return False, [], stocks
            if target_dt is None:
                target_dt, day_stocks, insti_map = check_dt, stocks, {}
            continue
        target_dt, day_stocks, insti_map = check_dt, stocks, insti
        break

    if target_dt is None or not day_stocks:
        print("找不到有效的當日收盤與法人數據，略過外資偷買篩選。")
        return False, [], day_stocks

    target_date_str = target_dt.strftime("%Y-%m-%d")
    ranked = sorted(day_stocks.values(), key=lambda x: x["amount"], reverse=True)
    zone = ranked[49:150]
    print(f"外資偷買基準日: {target_date_str} | 中堅戰區 50~150 名共 {len(zone)} 檔")

    candidates = []
    for s in zone:
        code = s["code"]
        ins = insti_map.get(code)
        if ins is None and not insti_map:
            ins = fetch_finmind_insti_single(dl, code, target_date_str)
        if not ins:
            continue
        net_shares = ins["foreign_net"] + ins["trust_net"]
        if net_shares <= 0 or s["amount"] <= 0:
            continue
        lock_ratio = (net_shares * s["close"]) / s["amount"] * 100.0
        if lock_ratio > 1.2:
            candidates.append((s, lock_ratio))

    print(f"外資偷買初篩（鎖碼比 > 1.2%）入圍：{len(candidates)} 檔")

    matched: list[dict] = []
    existing_list: list[str] = data["watchlists"].setdefault("foreign_stealth", [])
    meta_map: dict = data.setdefault("foreign_stealth_meta", {})
    names_map: dict = data.setdefault("stock_names", {})

    for s, lock_ratio in candidates:
        code = s["code"]
        hist_df = fetch_finmind_history(dl, code, days=430)
        if hist_df.empty or len(hist_df) < 60:
            continue
        hist_df = merge_live_bar(
            hist_df, target_date_str, s["close"], s["open"], s["high"], s["low"], s["amount"]
        )
        ind = compute_stock_indicators(hist_df)
        pos = ind["position_pct"]
        dist_ema60 = ind["dist_ema60"]
        if pos is None or dist_ema60 is None:
            continue

        if 25.0 <= pos <= 65.0 and -3.0 <= dist_ema60 <= 10.0:
            names_map[code] = s["name"]
            is_new = code not in existing_list
            if is_new:
                existing_list.append(code)
            prev_added = meta_map.get(code, {}).get("added_date", target_date_str)
            rec = {
                "code": code,
                "name": s["name"],
                "added_date": prev_added,
                "updated_date": target_date_str,
                "lock_ratio": clean_num(lock_ratio, 2),
                "position_pct": clean_num(pos, 1),
                "dist_ema60": clean_num(dist_ema60, 2),
                "close": clean_num(s["close"], 2),
                "amount": s["amount"],
                "is_new": is_new,
            }
            meta_map[code] = {
                "added_date": prev_added,
                "updated_date": target_date_str,
                "lock_ratio": rec["lock_ratio"],
                "position_pct": rec["position_pct"],
                "dist_ema60": rec["dist_ema60"],
            }
            matched.append(rec)

    matched.sort(key=lambda x: x["lock_ratio"] or 0, reverse=True)
    if target_date_str == now_tw.strftime("%Y-%m-%d"):
        data["state"]["foreign_stealth_done_date"] = target_date_str
    print(f"外資偷買最終符合：{len(matched)} 檔 -> {[m['code'] for m in matched]}")
    return True, matched, day_stocks


# ================= 行情抓取（Shioaji 快照） =================
def fetch_snapshots_shioaji(api: sj.Shioaji, codes: list[str]) -> tuple[dict[str, dict], dict[str, str]]:
    results: dict[str, dict] = {}
    name_map: dict[str, str] = {}
    if not codes:
        return results, name_map
    try:
        contracts = []
        for code in codes:
            c = api.Contracts.Stocks.get(code)
            if c:
                contracts.append(c)
                if getattr(c, "name", ""):
                    name_map[code] = str(c.name).strip()

        for i in range(0, len(contracts), 200):
            batch = contracts[i : i + 200]
            snaps = api.snapshots(batch)
            for snap in snaps:
                close = to_float(getattr(snap, "close", None))
                if close is None or close <= 0:
                    continue
                chg_price = to_float(getattr(snap, "change_price", None))
                prev_close = (close - chg_price) if chg_price is not None else None
                chg_rate = to_float(getattr(snap, "change_rate", None))
                if chg_rate is None and prev_close and prev_close > 0:
                    chg_rate = (close - prev_close) / prev_close * 100.0
                results[snap.code] = {
                    "name": name_map.get(snap.code, ""),
                    "close": clean_num(close, 2),
                    "prev_close": clean_num(prev_close, 2),
                    "open": clean_num(to_float(getattr(snap, "open", None)) or close, 2),
                    "high": clean_num(to_float(getattr(snap, "high", None)) or close, 2),
                    "low": clean_num(to_float(getattr(snap, "low", None)) or close, 2),
                    "change
