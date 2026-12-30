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
        f"https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?type=Daily§=EW&date={date_tpex}&response=json",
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
                    "change_rate": clean_num(chg_rate or 0.0, 2),
                    "volume": to_int(getattr(snap, "total_volume", 0)),
                    "amount": to_int(getattr(snap, "total_amount", 0)),
                }
    except Exception as e:
        print(f"Shioaji 抓取行情失敗: {e}")
    return results, name_map


def collect_all_codes(portfolio: list[dict], watchlists: dict[str, list[str]]) -> list[str]:
    return sorted(
        set(
            [str(h["code"]).strip() for h in portfolio if h.get("code")]
            + [str(c).strip() for lst in watchlists.values() for c in lst if str(c).strip()]
        )
    )


# ================= 警報去重紀錄器 =================
class AlertManager:
    STICKY_PREFIXES = ("CLOSE|", "FS|", "TN|", "ONCE|")

    def __init__(self, data: dict, now_tw: datetime):
        self.data = data
        self.time_str = now_tw.strftime("%H:%M")
        self.sent_keys: set[str] = set(data["state"].get("sent_alert_keys", []))
        self.seen_active_keys: set[str] = set()
        self.new_alerts: list[dict] = []

    def fire(
        self,
        dedup_key: str,
        source: str,
        code: str,
        name: str,
        message: str,
        persistent: bool = False,
    ) -> None:
        self.seen_active_keys.add(dedup_key)
        if not persistent and dedup_key in self.sent_keys:
            return
        if not persistent:
            self.sent_keys.add(dedup_key)
        rec = {
            "time": self.time_str,
            "source": source,
            "code": code,
            "name": name,
            "message": message,
        }
        self.new_alerts.append(rec)
        self.data.setdefault("alerts_today", []).append(rec)

    def finalize(self, update_active_recovery: bool = True) -> None:
        if update_active_recovery:
            kept = {
                k for k in self.sent_keys
                if k in self.seen_active_keys or k.startswith(self.STICKY_PREFIXES)
            }
            self.data["state"]["sent_alert_keys"] = sorted(kept)
        else:
            self.data["state"]["sent_alert_keys"] = sorted(self.sent_keys)


# ================= 休市日防呆（09:10 以後判定） =================
def check_is_trading_day(now_tw: datetime, mis_idx: dict[str, dict]) -> bool:
    if now_tw.weekday() >= 5:
        return False
    hhmm = now_tw.hour * 100 + now_tw.minute
    today_compact = now_tw.strftime("%Y%m%d")
    tse_date = mis_idx.get("tse", {}).get("date", "")
    if hhmm >= 910:
        if len(tse_date) == 8:
            return tse_date == today_compact
        if hhmm >= 1500:
            return len(fetch_daily_quotes_official(now_tw)) >= 100
    return True


def format_wind_header(mw: dict) -> str:
    tse = mw.get("tse", {})
    otc = mw.get("otc", {})
    return (
        f"[加權] {tse.get('wind', '-')}（{tse.get('delta_text', '-')}）｜"
        f"{tse.get('cycle', '-')} {tse.get('bias_pct', '-')}%\n"
        f"[櫃買] {otc.get('wind', '-')}（{otc.get('delta_text', '-')}）｜"
        f"{otc.get('cycle', '-')} {otc.get('bias_pct', '-')}%"
    )


# ================= 主程式 =================
def main() -> None:
    now_tw = datetime.now(TW_TZ)
    today_str = now_tw.strftime("%Y-%m-%d")
    hhmm = now_tw.hour * 100 + now_tw.minute
    is_manual = EVENT_NAME == "workflow_dispatch"
    is_friday = now_tw.weekday() == 4

    data = load_data()
    muted = bool(data.get("settings", {}).get("muted", False))

    # 換日自動重置當日警報與旗標（保留 growth_10 持股的 notified_keys）
    if data["state"].get("date") != today_str:
        data["state"]["date"] = today_str
        data["state"]["sent_alert_keys"] = []
        data["alerts_today"] = []

    mis_idx = fetch_twse_mis_indices()
    is_trading = check_is_trading_day(now_tw, mis_idx)

    if not is_manual and not is_trading:
        print(f"今日 ({today_str}) 台股休市，略過排程執行。")
        return

    # 決定執行模式
    if RUN_MODE == "after_market":
        do_intraday = False
        do_after_market = True
    elif RUN_MODE == "intraday":
        do_intraday = True
        do_after_market = False
    else:  # auto
        if hhmm >= 1700 and data["state"].get("foreign_stealth_done_date") != today_str:
            do_intraday = False
            do_after_market = True
        else:
            do_intraday = True
            do_after_market = False

    # 尾盤狀態判定：13:25 以後（搭配 CLOSE| 前綴當日去重，避免重整後標籤消失）
    is_closing_eval = do_intraday and hhmm >= 1325
    # 成值新上榜：每日僅交易日早上第一次掃描（>= 09:00 且今日尚未執行）執行一次
    should_run_turnover_new = (
        do_intraday
        and is_trading
        and hhmm >= 900
        and data["state"].get("turnover_new_done_date") != today_str
    )

    print(
        f"啟動監控 | 時間: {now_tw.strftime('%Y-%m-%d %H:%M')} | 觸發: {EVENT_NAME} | "
        f"模式: {RUN_MODE} (盤中={do_intraday}, 尾盤={is_closing_eval}, 成值新上榜={should_run_turnover_new}, "
        f"外資偷買={do_after_market}) | 交易日={is_trading} | 靜音={muted}"
    )

    dl = get_finmind_loader()
    alert_mgr = AlertManager(data, now_tw)
    watchlists = data["watchlists"]
    portfolio = data["portfolio"]
    stock_names = data["stock_names"]

    # ---------- 模式 A：盤後「外資偷買」（每日 18:00 累積制） ----------
    if do_after_market:
        ok, fs_matched, official_stocks = run_foreign_stealth_screen(
            data, dl, now_tw, is_manual=is_manual
        )
        if not ok:
            print("外資偷買本輪未取得完整數據，保留原資料結束。")
            return

        # 同步更新大盤風度圖與所有股池／持股最新報價與中文名稱
        api = None
        all_codes = collect_all_codes(portfolio, watchlists)
        quotes: dict[str, dict] = {}
        if SHIOAJI_API_KEY and SHIOAJI_SECRET_KEY:
            api = sj.Shioaji(simulation=False)
            try:
                api.login(api_key=SHIOAJI_API_KEY, secret_key=SHIOAJI_SECRET_KEY)
                data["market_wind"] = compute_market_wind(api, dl, mis_idx, now_tw)
                quotes, fetched_names = fetch_snapshots_shioaji(api, all_codes)
                for c, n in fetched_names.items():
                    if n:
                        stock_names[c] = n
            except Exception as e:
                print(f"Shioaji 盤後連線失敗（改用官方／FinMind 備援）: {e}")
                data["market_wind"] = compute_market_wind(None, dl, mis_idx, now_tw)
            finally:
                try:
                    api.logout()
                except Exception:
                    pass
        else:
            data["market_wind"] = compute_market_wind(None, dl, mis_idx, now_tw)

        # Shioaji 缺漏時以官方當日收盤報表補齊報價與中文名稱
        for c in all_codes:
            if c not in quotes and c in official_stocks:
                s = official_stocks[c]
                quotes[c] = {
                    "name": s["name"],
                    "close": clean_num(s["close"], 2),
                    "prev_close": data.get("quotes", {}).get(c, {}).get("prev_close"),
                    "open": clean_num(s["open"], 2),
                    "high": clean_num(s["high"], 2),
                    "low": clean_num(s["low"], 2),
                    "change_rate": data.get("quotes", {}).get(c, {}).get("change_rate", 0.0),
                    "volume": int(s["volume_shares"] // 1000),
                    "amount": s["amount"],
                }
                if s["name"]:
                    stock_names[c] = s["name"]
            elif c in quotes and quotes[c].get("name"):
                stock_names[c] = quotes[c]["name"]

        merged_quotes = dict(data.get("quotes", {}))
        for c in all_codes:
            if c in quotes:
                merged_quotes[c] = quotes[c]
        data["quotes"] = {c: merged_quotes[c] for c in all_codes if c in merged_quotes}

        # 更新既有持股的現價／純價差損益（保留盤後既有狀態標籤）
        pstatus = data.setdefault("portfolio_status", {})
        for h in portfolio:
            hid, code = h["id"], h["code"]
            q = data["quotes"].get(code)
            if not q or not q.get("close"):
                continue
            price = float(q["close"])
            avg_cost = float(h.get("avg_cost") or 0.0)
            shares = int(h.get("shares") or 0)
            pnl_amt = (price - avg_cost) * shares if (avg_cost > 0 and shares > 0) else 0.0
            pnl_pct = (price - avg_cost) / avg_cost * 100.0 if avg_cost > 0 else 0.0
            prev_st = pstatus.get(hid, {})
            default_tag = "持有中" if h.get("strategy") == "growth_10" else "正常"
            pstatus[hid] = {
                "code": code,
                "name": stock_names.get(code, ""),
                "strategy": h.get("strategy", "weekly_trend"),
                "close": clean_num(price, 2),
                "pnl_amt": clean_num(pnl_amt, 0),
                "pnl_pct": clean_num(pnl_pct, 2),
                "status_tag": prev_st.get("status_tag", default_tag),
                "status_level": prev_st.get("status_level", "normal"),
                "status_note": prev_st.get("status_note", ""),
                "below_ma_days": prev_st.get("below_ma_days", 0),
                "next_add_price": prev_st.get("next_add_price"),
                "dist_to_add_pct": prev_st.get("dist_to_add_pct"),
                "triggered_alert": prev_st.get("triggered_alert", ""),
            }

        new_only = [m for m in fs_matched if m["is_new"]]
        lines = [
            f"<b>🕵️ 外資偷買盤後篩選 ({now_tw.strftime('%m/%d %H:%M')})</b>",
            format_wind_header(data.get("market_wind", {})),
            "",
        ]
        if fs_matched:
            lines.append(f"今日符合：<b>{len(fs_matched)}</b> 檔（新匯入 {len(new_only)} 檔，已累積至網頁面板）")
            for m in fs_matched:
                tag = "🆕 " if m["is_new"] else ""
                lines.append(
                    f"• {tag}{m['code']} {m['name']}｜鎖碼 <b>{m['lock_ratio']}%</b>｜"
                    f"位階 {m['position_pct']}%｜距EMA60 {m['dist_ema60']:+.2f}%"
                )
                if m["is_new"]:
                    alert_mgr.fire(
                        f"FS|{today_str}|{m['code']}",
                        "外資偷買",
                        m["code"],
                        m["name"],
                        f"新匯入｜鎖碼 {m['lock_ratio']}% / 位階 {m['position_pct']}% / 距EMA60 {m['dist_ema60']:+.2f}%",
                    )
        else:
            lines.append("今日無符合（50–150 名、鎖碼 > 1.2%、位階 25–65%、距 EMA60 -3%～+10%）的新標的。")

        alert_mgr.finalize(update_active_recovery=False)
        data["state"]["last_updated"] = now_tw.strftime("%Y-%m-%d %H:%M")
        save_data(data)
        send_telegram("\n".join(lines), muted=muted)
        return

    # ---------- 模式 B：盤中／即時掃描 ----------
    api = None
    quotes: dict[str, dict] = {}
    newly_added_tn: list[str] = []

    if SHIOAJI_API_KEY and SHIOAJI_SECRET_KEY:
        api = sj.Shioaji(simulation=False)
        try:
            api.login(api_key=SHIOAJI_API_KEY, secret_key=SHIOAJI_SECRET_KEY)

            # 1. 更新大盤風度圖
            data["market_wind"] = compute_market_wind(api, dl, mis_idx, now_tw)

            # 2. 成值新上榜（每日僅早上第一次掃描覆蓋並推播一次）
            if should_run_turnover_new:
                new_top50 = find_turnover_new_top50(api, now_tw)
                if new_top50 is not None:
                    watchlists["turnover_new"] = new_top50
                    newly_added_tn = list(new_top50)
                    data["state"]["turnover_new_done_date"] = today_str

            # 3. 抓取全股池＋持股報價與中文名稱
            all_codes = collect_all_codes(portfolio, watchlists)
            quotes, fetched_names = fetch_snapshots_shioaji(api, all_codes)
            for c, n in fetched_names.items():
                if n:
                    stock_names[c] = n

            prev_quotes = data.get("quotes", {})
            data["quotes"] = {
                c: quotes[c] if c in quotes else prev_quotes[c]
                for c in all_codes
                if c in quotes or c in prev_quotes
            }
        except Exception as e:
            print(f"Shioaji 盤中連線失敗: {e}")
        finally:
            try:
                api.logout()
            except Exception:
                pass
    else:
        print("缺少 Shioaji API 金鑰，僅更新風度圖。")
        data["market_wind"] = compute_market_wind(None, dl, mis_idx, now_tw)

    if not quotes:
        quotes = data.get("quotes", {})

    otc_cycle = data.get("market_wind", {}).get("otc", {}).get("cycle", "交界循環")

    # 4. 針對「持股＋主動策略觀察股」抓取 FinMind 單股歷史
    need_4y: set[str] = set(watchlists.get("boss_type", []))
    need_18m: set[str] = set(watchlists.get("weekly_trend", [])) | set(watchlists.get("surge_week", []))
    for h in portfolio:
        strat = h.get("strategy", "")
        if strat == "boss_type":
            need_4y.add(h["code"])
        elif strat in ("weekly_trend", "surge_week"):
            need_18m.add(h["code"])

    indicators_map: dict[str, dict] = {}
    history_df_map: dict[str, pd.DataFrame] = {}

    for code in sorted(need_4y | need_18m):
        days = 1480 if code in need_4y else 560
        df = fetch_finmind_history(dl, code, days=days)
        q = quotes.get(code)
        if q and q.get("close") and is_trading:
            df = merge_live_bar(
                df, today_str, q["close"], q.get("open"), q.get("high"), q.get("low"), q.get("amount", 0)
            )
        if not df.empty:
            history_df_map[code] = df
            indicators_map[code] = compute_stock_indicators(df)

    # 5. 評估「觀察清單」策略達標買點（不限紅綠盤，有跌進目標區間即通知）
    watchlist_signals: dict[str, dict[str, str]] = {k: {} for k in STRATEGY_LABELS}

    # 5-1. 週趨勢 & 起漲週
    for wl_key in ("weekly_trend", "surge_week"):
        label = STRATEGY_LABELS[wl_key]
        for code in watchlists.get(wl_key, []):
            q = quotes.get(code)
            ind = indicators_map.get(code)
            if not q or not ind or not ind["has_history"]:
                continue
            price = float(q["close"])
            day_low = float(q.get("low") or price)
            ma5, ma10 = ind["ma5"], ind["ma10"]
            hit_5 = touched_ma(day_low, price, ma5, 0.005)
            hit_10 = touched_ma(day_low, price, ma10, 0.005)
            above_floor = (ma10 is None) or (price >= ma10 * 0.995)
            if (hit_5 or hit_10) and above_floor:
                zone_txt = "5MA/10MA" if (hit_5 and hit_10) else ("5MA" if hit_5 else "10MA")
                watchlist_signals[wl_key][code] = f"拉回至 {zone_txt} 進場區"
                alert_mgr.fire(
                    f"WL|{wl_key}|{code}|PB",
                    label,
                    code,
                    stock_names.get(code, ""),
                    f"拉回至 {zone_txt} 進場區（現價 {price}）",
                )

    # 5-2. 老闆型（月 MACD 柱往上，不限紅綠盤，依櫃買循環切換；半年線通用）
    for code in watchlists.get("boss_type", []):
        q = quotes.get(code)
        ind = indicators_map.get(code)
        if not q or not ind or not ind["has_history"]:
            continue
        m_h, m_hp = ind["month_hist"], ind["prev_month_hist"]
        if m_h is None or m_hp is None or m_h <= m_hp:
            continue

        price = float(q["close"])
        day_low = float(q.get("low") or price)
        ma10, ma20, ma60, ma120 = ind["ma10"], ind["ma20"], ind["ma60"], ind["ma120"]
        msgs: list[tuple[str, str]] = []

        # 半年線通用條件（不受風度循環限制）
        if touched_ma(day_low, price, ma120, 0.005):
            msgs.append((f"WL|boss_type|{code}|MA120", "碰到半年線，可打一筆（半年線停損）"))

        hit_60 = touched_ma(day_low, price, ma60, 0.005)
        if otc_cycle == "強風循環":
            if hit_60:
                msgs.append((f"WL|boss_type|{code}|MA60_2", "強風循環，碰到季線打第二筆"))
            elif ma10 and ma20 and min(ma10, ma20) <= price <= max(ma10, ma20):
                msgs.append((f"WL|boss_type|{code}|MA10_20_1", "強風循環，拉回 10MA～20MA 可打第一筆"))
            elif ma10 and ma20 and ma60 and (ma60 * 1.005 < price < min(ma10, ma20)):
                msgs.append((f"ONCE|WL|boss_type|{code}|MA20_60_ZONE", "強風循環，拉回 20MA～季線區間"))
        elif otc_cycle == "交界循環":
            if hit_60:
                msgs.append((f"WL|boss_type|{code}|MA60_2", "交界循環，碰到季線打第二筆"))
            elif ma20 and ma60 and (ma60 * 1.005 < price <= ma20):
                msgs.append((f"WL|boss_type|{code}|MA20_60_1", "交界循環，拉回 20MA～季線可打第一筆"))
        else:  # 無風循環
            if hit_60:
                msgs.append((f"WL|boss_type|{code}|MA60_1", "無風循環，碰到季線進場"))

        if msgs:
            watchlist_signals["boss_type"][code] = " / ".join(m[1] for m in msgs)
            name = stock_names.get(code, "")
            for dkey, txt in msgs:
                alert_mgr.fire(dkey, "老闆型", code, name, f"{txt}（現價 {price}）")

    # 5-3. 成值新上榜（僅早上第一次掃描記錄與通知）
    if should_run_turnover_new and newly_added_tn:
        for code in newly_added_tn:
            name = stock_names.get(code, "")
            q = quotes.get(code)
            p_txt = f"（現價 {q['close']}，{q['change_rate']:+.2f}%）" if q else ""
            watchlist_signals["turnover_new"][code] = "今日新上榜"
            alert_mgr.fire(
                f"TN|{today_str}|{code}",
                "成值新上榜",
                code,
                name,
                f"新擠進盤中成交值前 50 名{p_txt}",
            )
    elif data["state"].get("turnover_new_done_date") == today_str:
        for code in watchlists.get("turnover_new", []):
            watchlist_signals["turnover_new"][code] = "今日名單"

    data["watchlist_signals"] = watchlist_signals

    # 6. 評估「持股損益與監控狀態」
    portfolio_status: dict[str, dict] = {}

    for h in portfolio:
        hid = h["id"]
        code = h["code"]
        name = stock_names.get(code, "")
        strat = h.get("strategy", "weekly_trend")
        strat_label = STRATEGY_LABELS.get(strat, strat)
        avg_cost = float(h.get("avg_cost") or 0.0)
        shares = int(h.get("shares") or 0)
        buy_date = h.get("buy_date", "")

        q = quotes.get(code)
        ind = indicators_map.get(code)
        df = history_df_map.get(code)

        if not q or not q.get("close"):
            portfolio_status[hid] = {
                "code": code,
                "name": name,
                "strategy": strat,
                "close": None,
                "pnl_amt": None,
                "pnl_pct": None,
                "status_tag": "無報價",
                "status_level": "normal",
                "status_note": "",
                "below_ma_days": 0,
                "next_add_price": None,
                "dist_to_add_pct": None,
                "triggered_alert": "",
            }
            continue

        price = float(q["close"])
        pnl_amt = (price - avg_cost) * shares if (avg_cost > 0 and shares > 0) else 0.0
        pnl_pct = (price - avg_cost) / avg_cost * 100.0 if avg_cost > 0 else 0.0

        status_tag = "持有中" if strat == "growth_10" else "正常"
        status_level = "normal"
        status_note = ""
        below_ma_days = 0
        next_add_price = None
        dist_to_add_pct = None

        stop_alerts: list[tuple[str, str]] = []   # 優先 1：觸及停損
        exit_alerts: list[tuple[str, str]] = []   # 優先 2：出場提醒（停利／全出）
        half_alerts: list[tuple[str, str]] = []   # 優先 3：賣出一半
        near_notes: list[str] = []                # 優先 4：接近停損

        # ----- 策略一＆二：週趨勢 / 起漲週 -----
        if strat in ("weekly_trend", "surge_week"):
            if avg_cost > 0:
                if pnl_pct <= -5.0:
                    stop_alerts.append((f"PORT|{hid}|SL5", f"虧損已達 {pnl_pct:.2f}%（觸及 -5% 停損）"))
                elif pnl_pct <= -3.5:
                    near_notes.append(f"距 -5% 僅 {pnl_pct + 5.0:.2f}%")

                if pnl_pct >= 20.0:
                    half_alerts.append((f"PORT|{hid}|TP20", f"獲利達 {pnl_pct:+.2f}%（提醒賣出一半）"))

            if ind and ind["has_history"]:
                ma10 = ind["ma10"]
                if ma10 and price < ma10:
                    if buy_date == today_str:
                        status_note = "當日剛買（略過破 10MA）"
                    elif is_closing_eval:
                        if pnl_pct > 0:
                            exit_alerts.append((f"CLOSE|PORT|{hid}|MA10", f"獲利中尾盤跌破 10MA（{ma10:.2f}）"))
                        else:
                            stop_alerts.append((f"CLOSE|PORT|{hid}|MA10", f"尾盤跌破 10MA（{ma10:.2f}）出場"))
                    else:
                        near_notes.append(f"盤中破 10MA({ma10:.2f})")
                elif ma10 and price <= ma10 * 1.015:
                    near_notes.append(f"接近 10MA({ma10:.2f})")
                elif ma10 and not status_note:
                    status_note = f"守穩 10MA({ma10:.2f})"

                if is_closing_eval:
                    if is_friday and ind["prev_week_close"] and price < ind["prev_week_close"]:
                        msg = f"週五收低於上週五（{ind['prev_week_close']:.2f}）出場"
                        if pnl_pct > 0:
                            exit_alerts.append((f"CLOSE|PORT|{hid}|WPRICE", msg))
                        else:
                            stop_alerts.append((f"CLOSE|PORT|{hid}|WPRICE", msg))
                    if (
                        ind["week_hist"] is not None
                        and ind["prev_week_hist"] is not None
                        and ind["week_hist"] < ind["prev_week_hist"]
                    ):
                        exit_alerts.append((f"CLOSE|PORT|{hid}|WMACD", "週 MACD 柱狀體縮短（提醒全出）"))

        # ----- 策略三：老闆型 -----
        elif strat == "boss_type":
            half_year = bool(h.get("half_year_entry", False))
            target_ma_label = "半年線" if half_year else "季線"
            target_ma_val = ind["ma120"] if (ind and half_year) else (ind["ma60"] if ind else None)
            target_ma_ser = ind["ma120_series"] if (ind and half_year) else (ind["ma60_series"] if ind else None)

            if avg_cost > 0:
                if pnl_pct <= -8.0:
                    stop_alerts.append((f"PORT|{hid}|SL8", f"虧損已達 {pnl_pct:.2f}%（觸及 -8% 停損）"))
                elif pnl_pct <= -6.0:
                    near_notes.append(f"距 -8% 僅 {pnl_pct + 8.0:.2f}%")

                if pnl_pct >= 20.0:
                    half_alerts.append((f"PORT|{hid}|TP20", f"獲利達 {pnl_pct:+.2f}%（提醒賣出一半）"))

            if ind and ind["has_history"] and df is not None:
                below_ma_days = count_consecutive_below_ma(df, target_ma_ser, buy_date)
                if target_ma_val and price < target_ma_val:
                    if is_closing_eval and below_ma_days >= 6:
                        stop_alerts.append(
                            (f"CLOSE|PORT|{hid}|MA6D", f"{target_ma_label}連續 {below_ma_days} 日站不上（停損出場）")
                        )
                    else:
                        near_notes.append(f"破{target_ma_label} {below_ma_days}/6日")
                elif target_ma_val and price <= target_ma_val * 1.015:
                    near_notes.append(f"接近{target_ma_label}({target_ma_val:.2f})")
                elif target_ma_val:
                    status_note = f"守穩{target_ma_label}({target_ma_val:.2f})"

                # 獲利 > 0% 且「昨收 >= 20MA、今收 < 20MA」才發 20MA 停利
                ma20, ma20_prev = ind["ma20"], ind["ma20_prev"]
                prev_close = q.get("prev_close") or ind["prev_close_hist"]
                if (
                    is_closing_eval
                    and pnl_pct > 0
                    and ma20 and ma20_prev and prev_close
                    and prev_close >= ma20_prev
                    and price < ma20
                ):
                    exit_alerts.append((f"CLOSE|PORT|{hid}|MA20TP", f"獲利破月線 20MA({ma20:.2f}) 停利出場"))

        # ----- 策略四：成長型（無停損，跨日永久只通知 1 次） -----
        elif strat == "growth_10":
            tranche = int(h.get("tranche_count") or 1)
            last_bp = float(h.get("last_buy_price") or avg_cost)
            notified = set(h.get("notified_keys") or [])

            if last_bp > 0:
                next_add_price = clean_num(last_bp * 0.9, 2)
                if next_add_price and next_add_price > 0:
                    dist_to_add_pct = clean_num((price - next_add_price) / next_add_price * 100.0, 2)

                if tranche < 10 and price <= last_bp * 0.9:
                    g_key = f"growth_add_t{tranche}_p{last_bp:.4f}"
                    if g_key not in notified:
                        notified.add(g_key)
                        alert_mgr.fire(
                            f"PORT|{hid}|{g_key}",
                            strat_label,
                            code,
                            name,
                            f"已較上一筆下跌 10%，可進場第 {tranche + 1}/10 筆（現價 {price}）",
                            persistent=True,
                        )
                    status_tag = "可加碼"
                    status_level = "add"
                    status_note = f"已跌 10%｜可進第 {tranche + 1}/10 筆"
                elif tranche < 10 and next_add_price:
                    status_note = f"第 {tranche}/10 筆｜加碼價 {next_add_price}"
                else:
                    status_note = "已達 10/10 筆"

            if avg_cost > 0:
                if pnl_pct >= 100.0:
                    if "growth_tp100" not in notified:
                        notified.add("growth_tp100")
                        notified.add("growth_tp40")
                        alert_mgr.fire(
                            f"PORT|{hid}|TP100",
                            strat_label,
                            code,
                            name,
                            f"獲利達 {pnl_pct:+.2f}%（突破 +100%，提醒全賣）",
                            persistent=True,
                        )
                    status_tag = "全賣 +100%"
                    status_level = "tp100"
                    status_note = f"獲利 {pnl_pct:+.2f}%"
                elif pnl_pct >= 40.0:
                    if "growth_tp40" not in notified:
                        notified.add("growth_tp40")
                        alert_mgr.fire(
                            f"PORT|{hid}|TP40",
                            strat_label,
                            code,
                            name,
                            f"獲利達 {pnl_pct:+.2f}%（突破 +40%，提醒賣出一半）",
                            persistent=True,
                        )
                    status_tag = "賣一半 +40%"
                    status_level = "half"
                    status_note = f"獲利 {pnl_pct:+.2f}%"

            h["notified_keys"] = sorted(notified)

        # ----- 寫死標籤與推播優先序：觸及停損 > 出場提醒 > 賣出一半 > 接近停損 > 正常 -----
        triggered_msgs: list[str] = []
        if strat != "growth_10":
            if stop_alerts:
                status_tag = "觸及停損"
                status_level = "stop"
                status_note = stop_alerts[0][1]
                for dkey, msg in stop_alerts + exit_alerts:
                    alert_mgr.fire(dkey, strat_label, code, name, msg)
                    triggered_msgs.append(msg)
            elif exit_alerts:
                status_tag = "出場提醒"
                status_level = "exit"
                status_note = exit_alerts[0][1]
                for dkey, msg in exit_alerts:
                    alert_mgr.fire(dkey, strat_label, code, name, msg)
                    triggered_msgs.append(msg)
            elif half_alerts:
                status_tag = "賣出一半"
                status_level = "half"
                status_note = half_alerts[0][1]
                for dkey, msg in half_alerts:
                    alert_mgr.fire(dkey, strat_label, code, name, msg)
                    triggered_msgs.append(msg)
            elif near_notes:
                status_tag = "接近停損"
                status_level = "near"
                status_note = " / ".join(near_notes)

        portfolio_status[hid] = {
            "code": code,
            "name": name,
            "strategy": strat,
            "close": clean_num(price, 2),
            "pnl_amt": clean_num(pnl_amt, 0),
            "pnl_pct": clean_num(pnl_pct, 2),
            "status_tag": status_tag,
            "status_level": status_level,
            "status_note": status_note,
            "below_ma_days": below_ma_days,
            "next_add_price": next_add_price,
            "dist_to_add_pct": dist_to_add_pct,
            "triggered_alert": "；".join(triggered_msgs),
        }

    data["portfolio_status"] = portfolio_status
    if is_closing_eval:
        data["state"]["closing_done_date"] = today_str
    data["state"]["last_updated"] = now_tw.strftime("%Y-%m-%d %H:%M")

    alert_mgr.finalize(update_active_recovery=True)
    save_data(data)

    # 7. Telegram 推播（平常僅有新警報才推；手動觸發則回報完成摘要）
    header_wind = format_wind_header(data.get("market_wind", {}))
    if alert_mgr.new_alerts:
        lines = [
            f"<b>🚨 台股策略警報 ({now_tw.strftime('%m/%d %H:%M')})</b>",
            header_wind,
            "",
        ]
        for a in alert_mgr.new_alerts:
            lines.append(f"• <b>[{a['source']}] {a['code']} {a['name']}</b>：{a['message']}")
        send_telegram("\n".join(lines), muted=muted)
    elif is_manual:
        lines = [
            f"<b>📊 台股手動掃描完成 ({now_tw.strftime('%m/%d %H:%M')})</b>",
            header_wind,
            "",
            "本次無新觸發警報，網頁報價、中文名稱與風度圖已更新。",
        ]
        send_telegram("\n".join(lines), muted=muted)
    else:
        print("本次排程無新觸發警報，不發送重複 Telegram 通知。")


if __name__ == "__main__":
    main()
