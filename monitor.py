import json
import os
from datetime import datetime, timedelta, timezone
import requests
import shioaji as sj
from FinMind.data import DataLoader

# 讀取環境變數（從 GitHub Secrets 取得）
SHIOAJI_API_KEY = os.environ.get("SHIOAJI_API_KEY", "")
SHIOAJI_SECRET_KEY = os.environ.get("SHIOAJI_SECRET_KEY", "")
FINMIND_TOKEN = os.environ.get("FINMIND_TOKEN", "")
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "")

# 功能開關：未來要啟用 FinMind 籌碼查詢（例如外資偷吃）時，改成 True 即可
ENABLE_FINMIND_CHIP = False

TW_TZ = timezone(timedelta(hours=8))


def send_telegram(message: str) -> None:
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print("缺少 Telegram 設定，略過發送通知。")
        return
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TG_CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
    }
    try:
        resp = requests.post(url, json=payload, timeout=10)
        resp.raise_for_status()
        print("Telegram 通知發送成功")
    except Exception as e:
        print(f"Telegram 通知發送失敗: {e}")


def load_data(path: str = "data.json") -> dict:
    if not os.path.exists(path):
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
            "settings": {"muted": False},
        }
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("watchlists", {}).setdefault("turnover_new", [])
    return data


def save_data(data: dict, path: str = "data.json") -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def is_regular_stock(code: str) -> bool:
    """只保留純 4 碼普通股，排除 00 開頭的 ETF 與權證"""
    code = str(code).strip()
    return len(code) == 4 and code.isdigit() and not code.startswith("00")


def find_turnover_new_top50(api: sj.Shioaji) -> list[str] | None:
    """
    找出「今日盤中即時成交值前50名（不含ETF）」
    但「前5個已收盤交易日都不在前50名」的純個股代號。
    回傳 None 代表抓取失敗或資料不足，不覆蓋原本的 data.json。
    """
    if not FINMIND_TOKEN:
        print("缺少 FINMIND_TOKEN，略過成值新上榜篩選。")
        return None

    try:
        # 1. 用 Shioaji 抓當日即時成交值排行（先抓 150 檔緩衝，濾掉 ETF 後取滿 50 檔純個股）
        scanners = api.scanners(
            scanner_type=sj.constant.ScannerType.AmountRank,
            count=150,
        )
        today_list = [str(s.code) for s in scanners if is_regular_stock(s.code)][:50]
        today_top50 = set(today_list)

        if len(today_top50) < 10:
            print(f"Shioaji 當日成交值排行異常（濾完只剩 {len(today_top50)} 檔），略過比對。")
            return None

        # 2. 用 FinMind 抓「過去 5 個已收盤交易日」的成交值前 50 名（不含 ETF）
        dl = DataLoader()
        dl.login_by_token(api_token=FINMIND_TOKEN)
        today_str = datetime.now(TW_TZ).strftime("%Y-%m-%d")
        start_date = (datetime.now(TW_TZ) - timedelta(days=18)).strftime("%Y-%m-%d")
        df = dl.taiwan_stock_daily(start_date=start_date)

        if df.empty or "Trading_money" not in df.columns:
            print("FinMind 歷史日線為空或缺少 Trading_money 欄位，略過比對。")
            return None

        # 只保留純 4 碼非 00 開頭的普通股，且日期嚴格小於今天
        df = df[
            df["stock_id"].apply(is_regular_stock)
            & (df["date"] < today_str)
        ].copy()

        trading_dates = sorted(df["date"].unique())
        if len(trading_dates) < 5:
            print(f"過去已收盤交易日不足 5 天（只抓到 {len(trading_dates)} 天），略過比對。")
            return None

        prev_5_dates = trading_dates[-5:]
        prev_5_top50 = set()
        for d in prev_5_dates:
            top50_d = (
                df[df["date"] == d]
                .nlargest(50, "Trading_money")["stock_id"]
                .tolist()
            )
            prev_5_top50.update(top50_d)

        new_entries = sorted(today_top50 - prev_5_top50)
        print(
            f"成值新上榜完成 | 比對基準日: {prev_5_dates} | "
            f"今日前50純個股: {len(today_top50)} 檔 | 新上榜: {len(new_entries)} 檔 -> {new_entries}"
        )
        return new_entries

    except Exception as e:
        print(f"篩選成值新上榜失敗（不影響其他報價）: {e}")
        return None


def fetch_latest_prices_shioaji(api: sj.Shioaji, codes: list[str]) -> dict[str, dict]:
    results = {}
    if not codes:
        return results
    try:
        contracts = []
        for code in codes:
            c = api.Contracts.Stocks.get(code)
            if c:
                contracts.append(c)
        if contracts:
            snapshots = api.snapshots(contracts)
            for snap in snapshots:
                results[snap.code] = {
                    "close": snap.close,
                    "change_rate": round(snap.change_rate, 2) if snap.change_rate is not None else 0.0,
                    "volume": snap.total_volume,
                }
    except Exception as e:
        print(f"Shioaji 抓取行情失敗: {e}")
    return results


def check_finmind_chip(code: str) -> str:
    """保留 FinMind 籌碼路徑備用，目前由 ENABLE_FINMIND_CHIP 控制不主動呼叫"""
    if not ENABLE_FINMIND_CHIP or not FINMIND_TOKEN:
        return ""
    try:
        dl = DataLoader()
        dl.login_by_token(api_token=FINMIND_TOKEN)
        start_date = (datetime.now(TW_TZ) - timedelta(days=10)).strftime("%Y-%m-%d")
        df = dl.taiwan_stock_institutional_investors(
            stock_id=code, start_date=start_date
        )
        if df.empty:
            return ""
        foreign = df[df["name"].str.contains("Foreign", na=False)]
        if foreign.empty:
            return ""
        net_buy = (foreign["buy"] - foreign["sell"]).sum()
        return f"外資近10日淨買超: {int(net_buy // 1000)} 張"
    except Exception as e:
        print(f"FinMind 查詢 {code} 失敗: {e}")
        return ""


def main():
    now_tw = datetime.now(TW_TZ)
    data = load_data()

    if data.get("settings", {}).get("muted", False):
        print("目前處於靜音模式，略過本次監控。")
        return

    watchlists = data.get("watchlists", {})
    portfolio = data.get("portfolio", [])

    strategy_names = {
        "weekly_trend": "週趨勢",
        "surge_week": "週漲勢",
        "boss_type": "主力型",
        "growth_10": "成長10",
        "foreign_stealth": "外資偷吃",
        "turnover_new": "成值新上榜",
    }

    quotes = {}
    if SHIOAJI_API_KEY and SHIOAJI_SECRET_KEY:
        api = sj.Shioaji(simulation=False)
        try:
            api.login(api_key=SHIOAJI_API_KEY, secret_key=SHIOAJI_SECRET_KEY)

            # 1. 更新「成值新上榜」（Shioaji 當日即時前50 vs FinMind 前5日）
            new_top50 = find_turnover_new_top50(api)
            if new_top50 is not None:
                watchlists["turnover_new"] = new_top50
                data["watchlists"] = watchlists
                save_data(data)

            # 2. 抓取所有股池最新報價
            all_codes = sorted(
                set(
                    [str(c) for c in portfolio]
                    + [str(c) for lst in watchlists.values() for c in lst]
                )
            )
            quotes = fetch_latest_prices_shioaji(api, all_codes)
        except Exception as e:
            print(f"Shioaji 連線失敗: {e}")
        finally:
            try:
                api.logout()
            except Exception:
                pass

    all_codes = sorted(
        set(
            [str(c) for c in portfolio]
            + [str(c) for lst in watchlists.values() for c in lst]
        )
    )

    if not all_codes:
        send_telegram(
            f"<b>🤖 股票監控系統測試連線成功</b>\n"
            f"時間：{now_tw.strftime('%Y-%m-%d %H:%M')}\n"
            f"目前 <code>data.json</code> 尚未加入觀察股票，請隨時新增！"
        )
        return

    lines = [f"<b>📊 台股盤中監控報告</b> ({now_tw.strftime('%m/%d %H:%M')})"]

    if portfolio:
        lines.append("\n<b>【持股追蹤】</b>")
        for code in portfolio:
            q = quotes.get(str(code))
            if q:
                lines.append(f"• {code}：<b>{q['close']}</b> ({q['change_rate']:+.2f}%) 量:{q['volume']}")
            else:
                lines.append(f"• {code}：尚無即時報價")

    for key, label in strategy_names.items():
        codes = watchlists.get(key, [])
        if not codes:
            continue
        lines.append(f"\n<b>【{label}】</b>")
        for code in codes:
            q = quotes.get(str(code))
            extra = f" | {check_finmind_chip(str(code))}" if (ENABLE_FINMIND_CHIP and key == "foreign_stealth") else ""
            if q:
                lines.append(f"• {code}：<b>{q['close']}</b> ({q['change_rate']:+.2f}%){extra}")
            else:
                lines.append(f"• {code}：尚無即時報價{extra}")

    send_telegram("\n".join(lines))


if __name__ == "__main__":
    main()
