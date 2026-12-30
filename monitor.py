import json
import os
from datetime import datetime, timedelta, timezone
import numpy as np
import pandas as pd
import requests
import shioaji as sj
from FinMind.data import DataLoader

# 讀取環境變數（從 GitHub Secrets 取得）
SHIOAJI_API_KEY = os.environ.get("SHIOAJI_API_KEY", "")
SHIOAJI_SECRET_KEY = os.environ.get("SHIOAJI_SECRET_KEY", "")
FINMIND_TOKEN = os.environ.get("FINMIND_TOKEN", "")
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "")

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
            },
            "settings": {"muted": False},
        }
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def fetch_latest_prices_shioaji(codes: list[str]) -> dict[str, dict]:
    results = {}
    if not codes or not SHIOAJI_API_KEY or not SHIOAJI_SECRET_KEY:
        return results
    api = sj.Shioaji(simulation=False)
    try:
        api.login(api_key=SHIOAJI_API_KEY, secret_key=SHIOAJI_SECRET_KEY)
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
        print(f"Shioaji 連線或抓取行情失敗: {e}")
    finally:
        try:
            api.logout()
        except Exception:
            pass
    return results


def check_finmind_chip(code: str) -> str:
    if not FINMIND_TOKEN:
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
    }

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

    quotes = fetch_latest_prices_shioaji(all_codes)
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
            extra = f" | {check_finmind_chip(str(code))}" if key == "foreign_stealth" else ""
            if q:
                lines.append(f"• {code}：<b>{q['close']}</b> ({q['change_rate']:+.2f}%){extra}")
            else:
                lines.append(f"• {code}：尚無即時報價{extra}")

    send_telegram("\n".join(lines))


if __name__ == "__main__":
    main()
