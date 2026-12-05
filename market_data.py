"""
Market Data Fetcher & Aggregator
Collects data from Yahoo Finance, Naver Finance API, CNN Fear & Greed, and KRX Cache.
"""

import os
import sys

# Python 3.12+ 및 Streamlit Cloud 환경에서 pykrx의 pkg_resources 모듈 임포트 에러 방지용 shim
try:
    import pkg_resources
except Exception:
    try:
        import setuptools.command
        import pkg_resources
    except Exception:
        import types
        pkg_mock = types.ModuleType("pkg_resources")
        pkg_mock.resource_filename = lambda *args, **kwargs: ""
        pkg_mock.resource_string = lambda *args, **kwargs: b""
        pkg_mock.Requirement = type("Requirement", (), {"parse": lambda s: s})
        pkg_mock.get_distribution = lambda *args, **kwargs: type("Dist", (), {"version": "1.0.0"})()
        sys.modules["pkg_resources"] = pkg_mock

import json
import sqlite3
from pathlib import Path
import requests
import subprocess
import threading
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
import pandas as pd
import yfinance as yf
import FinanceDataReader as fdr
from concurrent.futures import ThreadPoolExecutor
from bs4 import BeautifulSoup
import pytz
import math
from config import INDICATORS_META, INTEGER_ONLY_TICKERS, KRX_HOLIDAYS

_krx_update_lock = threading.Lock()
_krx_updating = False
_pykrx_patched = True

def patch_pykrx_auth():
    """No-op: KRX direct authentication is decoupled. All KRX data is served via SQLite cache DB."""
    pass

def load_krx_auth():
    """No-op: KRX direct authentication is decoupled. All KRX data is served via SQLite cache DB."""
    pass

def get_krx_db_path():
    """Locate the centralized KRX SQLite cache DB."""
    from pathlib import Path
    server_db = Path("/home/ubuntu/apps/data/krx_market_cache.db")
    if server_db.exists():
        return server_db

    current_dir = Path(__file__).resolve().parent
    local_db = current_dir.parent / "00 Bookmarks" / "data" / "krx_market_cache.db"
    if local_db.exists():
        return local_db

    app_db = current_dir / "data" / "krx_market_cache.db"
    if app_db.exists():
        return app_db

    return local_db

def format_iso_date(date_str):
    if isinstance(date_str, str):
        clean_date = date_str.replace('/', '-').split('T')[0]
        dt = datetime.strptime(clean_date, "%Y-%m-%d")
    else:
        dt = date_str
    return dt.strftime("%Y-%m-%dT00:00:00.000Z")

def get_data_path(filename):
    """Return absolute path to a file inside the local data/ directory."""
    script_dir = os.path.dirname(os.path.abspath(__file__))
    data_dir = os.path.join(script_dir, "data")
    os.makedirs(data_dir, exist_ok=True)
    return os.path.join(data_dir, filename)

def fetch_kofia_deposits_credit(start_date, end_date):
    """Fetch customer deposits and credit balance directly from KOFIA FreeSIS API."""
    url = "https://freesis.kofia.or.kr/meta/getMetaDataList.do"
    headers = {
        "Content-Type": "application/json; charset=UTF-8",
        "Referer": "https://freesis.kofia.or.kr/stat/FreeSIS.do",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "X-Requested-With": "XMLHttpRequest"
    }
    deposit_map = {}
    payload_dep = {
        "dmSearch": {
            "tmpV40": "1000000",
            "tmpV41": "1",
            "tmpV1": "D",
            "tmpV45": start_date,
            "tmpV46": end_date,
            "OBJ_NM": "STATSCU0100000060BO"
        }
    }
    try:
        res_dep = requests.post(url, headers=headers, json=payload_dep, timeout=5)
        if res_dep.status_code == 200:
            items = res_dep.json().get("ds1", [])
            for item in items:
                date_raw = str(item.get("TMPV1"))
                if len(date_raw) == 8:
                    date_str = f"{date_raw[0:4]}-{date_raw[4:6]}-{date_raw[6:8]}"
                    val = float(item.get("TMPV2", 0)) * 0.01
                    deposit_map[date_str] = round(val, 2)
    except Exception as e:
        print(f"Error fetching KOFIA deposits: {e}")

    credit_map = {}
    payload_cred = {
        "dmSearch": {
            "tmpV40": "1000000",
            "tmpV41": "1",
            "tmpV1": "D",
            "tmpV45": start_date,
            "tmpV46": end_date,
            "OBJ_NM": "STATSCU0100000070BO"
        }
    }
    try:
        res_cred = requests.post(url, headers=headers, json=payload_cred, timeout=5)
        if res_cred.status_code == 200:
            items = res_cred.json().get("ds1", [])
            for item in items:
                date_raw = str(item.get("TMPV1"))
                if len(date_raw) == 8:
                    date_str = f"{date_raw[0:4]}-{date_raw[4:6]}-{date_raw[6:8]}"
                    val = float(item.get("TMPV2", 0)) * 0.01
                    credit_map[date_str] = round(val, 2)
    except Exception as e:
        print(f"Error fetching KOFIA credit: {e}")

    return deposit_map, credit_map

def fetch_kofia_liquidation(start_date, end_date):
    """Fetch margin call liquidation amount directly from KOFIA FreeSIS API."""
    url = "https://freesis.kofia.or.kr/meta/getMetaDataList.do"
    headers = {
        "Content-Type": "application/json; charset=UTF-8",
        "Referer": "https://freesis.kofia.or.kr/stat/FreeSIS.do",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "X-Requested-With": "XMLHttpRequest"
    }
    liq_map = {}
    payload = {
        "dmSearch": {
            "tmpV40": "1000000",
            "tmpV41": "1",
            "tmpV1": "D",
            "tmpV45": start_date,
            "tmpV46": end_date,
            "OBJ_NM": "STATSCU0100000060BO"
        }
    }
    try:
        res = requests.post(url, headers=headers, json=payload, timeout=5)
        if res.status_code == 200:
            items = res.json().get("ds1", [])
            for item in items:
                date_raw = str(item.get("TMPV1"))
                if len(date_raw) == 8:
                    date_str = f"{date_raw[0:4]}-{date_raw[4:6]}-{date_raw[6:8]}"
                    val = float(item.get("TMPV6", 0)) * 0.01
                    liq_map[date_str] = round(val, 2)
    except Exception as e:
        print(f"Error fetching KOFIA liquidation: {e}")
    return liq_map

_CACHED_TRADING_DAYS = None

def get_krx_trading_days(count=120):
    """
    한국거래소(KRX)의 실제 거래일(개장일) 목록을 반환합니다.
    1. 네이버 증시 API를 통해 실시간 실제 거래일 리스트를 우선 확보
    2. 실패 시 사전 정의된 휴장일 캘린더 및 주말 제외 알고리즘으로 폴백
    """
    global _CACHED_TRADING_DAYS
    if _CACHED_TRADING_DAYS is not None and len(_CACHED_TRADING_DAYS) >= count:
        return _CACHED_TRADING_DAYS
        
    days = []
    headers = {'User-Agent': 'Mozilla/5.0'}
    pages_needed = (count + 59) // 60
    for page in range(1, pages_needed + 1):
        try:
            url = f'https://m.stock.naver.com/api/stock/005930/price?pageSize=60&page={page}'
            r = requests.get(url, headers=headers, timeout=3)
            if r.status_code == 200:
                items = r.json()
                if items:
                    days.extend([item['localTradedAt'].replace('-', '') for item in items])
                else:
                    break
        except Exception:
            pass
            
    if days:
        _CACHED_TRADING_DAYS = sorted(list(set(days)))
        return _CACHED_TRADING_DAYS
        
    fallback_days = []
    now_kst = datetime.now(KST)
    d = now_kst
    for _ in range(count * 3):
        d_str = d.strftime('%Y%m%d')
        if d.weekday() < 5 and d_str not in KRX_HOLIDAYS:
            fallback_days.append(d_str)
            if len(fallback_days) >= count:
                break
        d -= timedelta(days=1)
        
    _CACHED_TRADING_DAYS = sorted(fallback_days)
    return _CACHED_TRADING_DAYS

def is_krx_trading_day(date_str):
    """주어진 날짜(YYYYMMDD 또는 YYYY-MM-DD)가 실제 거래일인지 판별합니다."""
    clean_date = str(date_str).replace('-', '')
    trading_days = get_krx_trading_days(120)
    if clean_date in trading_days:
        return True
    try:
        dt = datetime.strptime(clean_date, "%Y%m%d")
        return (dt.weekday() < 5) and (clean_date not in KRX_HOLIDAYS)
    except:
        return False

def get_latest_expected_trading_day(target_date: str = None) -> str:
    """
    가장 최근 거래 완료된 실제 영업일 YYYY-MM-DD 반환.
    - target_date가 전달된 경우: 해당 날짜가 거래일이면 그대로, 휴장일이면 직전 실제 거래일로 자동 보정
    - target_date가 없는 경우: KST 기준 15:45 이전이거나 오늘이 휴장일이면 최신 마감 거래일 반환
    """
    trading_days = get_krx_trading_days(120)
    
    if target_date:
        clean_date = str(target_date).replace('-', '')
        if clean_date in trading_days:
            return f"{clean_date[:4]}-{clean_date[4:6]}-{clean_date[6:]}"
        earlier = [d for d in trading_days if d <= clean_date]
        if earlier:
            d_res = earlier[-1]
            return f"{d_res[:4]}-{d_res[4:6]}-{d_res[6:]}"
        try:
            dt = datetime.strptime(clean_date, "%Y%m%d")
            while True:
                d_str = dt.strftime("%Y%m%d")
                if dt.weekday() < 5 and d_str not in KRX_HOLIDAYS:
                    return f"{d_str[:4]}-{d_str[4:6]}-{d_str[6:]}"
                dt -= timedelta(days=1)
        except Exception:
            return str(target_date)

    now_kst = datetime.now(KST)
    today_str = now_kst.strftime('%Y%m%d')

    if now_kst.hour > 15 or (now_kst.hour == 15 and now_kst.minute >= 45):
        if today_str in trading_days:
            return f"{today_str[:4]}-{today_str[4:6]}-{today_str[6:]}"

    prior_days = [d for d in trading_days if d < today_str]
    if prior_days:
        d_res = prior_days[-1]
        return f"{d_res[:4]}-{d_res[4:6]}-{d_res[6:]}"

    fallback_str = trading_days[-1] if trading_days else (now_kst - timedelta(days=1)).strftime('%Y%m%d')
    return f"{fallback_str[:4]}-{fallback_str[4:6]}-{fallback_str[6:]}"

_cache_file_lock = threading.Lock()
_krx_pykrx_lock = threading.Lock()

def update_krx_cache_json(updates: dict):
    """Thread-safe update helper for krx_cache.json."""
    with _cache_file_lock:
        cache_path = os.path.join(os.path.dirname(__file__), "krx_cache.json")
        try:
            c_data = {}
            if os.path.exists(cache_path):
                with open(cache_path, "r", encoding="utf-8") as f:
                    c_data = json.load(f)
            c_data.update(updates)
            c_data["_meta"] = {"last_batch_update": datetime.now(KST).isoformat()}
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(c_data, f, indent=2, ensure_ascii=False)
        except Exception as e:
            print(f"Error updating krx_cache.json: {e}")

def get_latest_expected_kofia_date(now_kst=None) -> str:
    """
    Returns the expected latest available KOFIA date (YYYY-MM-DD).
    KOFIA FreeSIS publishes trading day T statistics on trading day T+1 around 16:00~18:00 KST.
    - Trading day T before 18:00 KST: latest available is T-2 trading day (e.g. Friday on Tuesday morning).
    - Trading day T after 18:00 KST: latest available is T-1 trading day (e.g. Monday on Tuesday evening).
    - Non-trading days (weekend/holiday): latest available is the last completed trading day (e.g. Friday).
    """
    if now_kst is None:
        now_kst = datetime.now(KST)
    trading_days = get_krx_trading_days(30)
    today_str = now_kst.strftime('%Y%m%d')
    is_trading_day = is_krx_trading_day(today_str)
    past_days = [d for d in trading_days if d < today_str]
    if not past_days:
        return ""

    if is_trading_day:
        if now_kst.hour >= 18:
            d_res = past_days[-1]
        else:
            d_res = past_days[-2] if len(past_days) >= 2 else past_days[-1]
    else:
        d_res = past_days[-1]

    return f"{d_res[:4]}-{d_res[4:6]}-{d_res[6:]}"

def get_latest_expected_night_date(now_kst=None) -> str:
    """
    Returns the expected date (YYYY-MM-DD) of the latest completed or active KOSPI200 night futures session.
    Trading session schedule: 18:00 KST (Day T) ~ 06:00 KST (Day T+1).
    - Tue ~ Fri (06:00 ~ 23:59 KST): Night session ended at 06:00 KST this morning, date is today YYYY-MM-DD.
    - Sat: Friday night session ended at 06:00 KST Saturday morning, date is Saturday (or Friday).
    - Sun or Mon (< 18:00 KST): Latest closed session was Friday's session.
    - Mon (>= 18:00 KST) or Tue~Fri (< 06:00 KST): Night session is currently active, date is today.
    """
    if now_kst is None:
        now_kst = datetime.now(KST)
    weekday = now_kst.weekday() # 0=Mon, 1=Tue, ..., 4=Fri, 5=Sat, 6=Sun
    hour = now_kst.hour

    if weekday in (1, 2, 3, 4) and hour >= 6:
        return now_kst.strftime("%Y-%m-%d")
    if weekday == 5:
        return now_kst.strftime("%Y-%m-%d")
    if weekday == 6 or (weekday == 0 and hour < 18):
        days_to_fri = (weekday - 4) if weekday == 6 else 3
        fri = now_kst - timedelta(days=days_to_fri)
        return fri.strftime("%Y-%m-%d")
    return now_kst.strftime("%Y-%m-%d")

def trigger_krx_background_update(wait=False):
    """No-op: All KRX data is served via SQLite cache DB."""
    pass


def get_fear_and_greed():
    """Fetch CNN Fear & Greed Index score and historical data."""
    try:
        url = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": "https://edition.cnn.com/markets/fear-and-greed"
        }
        res = requests.get(url, headers=headers, timeout=5)
        if res.status_code == 200:
            data = res.json()
            fg = data.get("fear_and_greed", {})
            score = fg.get("score")
            prev_close = fg.get("previous_close", score)
            change_amt = score - prev_close if score is not None and prev_close is not None else 0
            change_pct = (change_amt / prev_close) * 100 if prev_close else 0

            hist_raw = data.get("fear_and_greed_historical", {}).get("data", [])
            history = [
                {"date": datetime.fromtimestamp(item["x"] / 1000).strftime("%Y-%m-%d"), "value": round(float(item["y"]), 2)}
                for item in hist_raw if "x" in item and "y" in item
            ][-200:]

            return {
                "ticker": "FEAR_GREED",
                "name": INDICATORS_META.get("FEAR_GREED", {}).get("name", "CNN Fear & Greed Index"),
                "price": round(score, 1) if score is not None else None,
                "change_amt": round(change_amt, 1),
                "change_percent": round(change_pct, 2),
                "open": None, "high": None, "low": None, "close": round(score, 1) if score is not None else None,
                "history": history,
                "negative_favorable": False,
                "is_integer_only": False,
                "is_percent": False
            }
    except Exception as e:
        print(f"Error fetching Fear & Greed: {e}")
    return None

def get_krx_cache_data(force_update=False, wait=False):
    """Read data from local krx_cache.json if available."""
    cache_path = os.path.join(os.path.dirname(__file__), "krx_cache.json")
    if not os.path.exists(cache_path):
        try:
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump({}, f)
        except Exception:
            pass


    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            krx_raw = json.load(f)

        krx_map = {}
        key_to_ticker = {
            "vkospi": "VKOSPI",
            "kospi200_night": "KOSPI200_NIGHT",
            "kospi200_futures": "KOSPI200_FUTURES",
            "kospi_rsi": "KOSPI_RSI",
            "kospi_adr": "ADR_INFO",
            "per": "KOSPI_PER",
            "pbr": "KOSPI_PBR",
            "kospi_trade_value": "KOSPI_TRADE_VALUE",
            "customer_deposits": "CUSTOMER_DEPOSITS",
            "credit_balance": "CREDIT_BALANCE",
            "margin_call": "MARGIN_CALL"
        }

        for json_key, ticker in key_to_ticker.items():
            item = krx_raw.get(json_key)
            if not item:
                continue

            meta = INDICATORS_META.get(ticker, {})
            hist_raw = item.get("history", [])
            history = []
            for h in hist_raw:
                d_str = h.get("date", "").split("T")[0]
                val = h.get("value")
                if d_str and val is not None:
                    history.append({"date": d_str, "value": val})

            krx_map[ticker] = {
                "ticker": ticker,
                "name": meta.get("name", ticker),
                "price": item.get("price"),
                "change_amt": item.get("changeAmt"),
                "change_percent": item.get("changePercent"),
                "open": item.get("open"),
                "high": item.get("high"),
                "low": item.get("low"),
                "close": item.get("close"),
                "history": history[-200:],
                "negative_favorable": meta.get("negative_favorable", False),
                "is_integer_only": ticker in INTEGER_ONLY_TICKERS,
                "is_percent": meta.get("is_percent", False),
                "trade_date": history[-1]["date"] if history else None
            }
        return krx_map
    except Exception as e:
        print(f"Error reading krx_cache.json: {e}")
        return {}

def fetch_naver_price(ticker):
    """Fetch recent price data for Korean stocks, indices, and futures using Naver Mobile API (up to 200 trading days)."""
    try:
        if ticker == "^KS11":
            url_type = "index"
            naver_code = "KOSPI"
        elif ticker == "^KQ11":
            url_type = "index"
            naver_code = "KOSDAQ"
        elif ticker == "KOSPI200_FUTURES":
            url_type = "index"
            naver_code = "FUT"
        else:
            url_type = "stock"
            naver_code = ticker.replace(".KS", "").replace(".KQ", "")

        headers = {"User-Agent": "Mozilla/5.0"}
        raw_items = []
        for p in range(1, 5):
            url = f"https://m.stock.naver.com/api/{url_type}/{naver_code}/price?pageSize=60&page={p}"
            res = requests.get(url, headers=headers, timeout=4)
            if res.status_code == 200:
                p_data = res.json()
                if isinstance(p_data, list) and len(p_data) > 0:
                    raw_items.extend(p_data)
                else:
                    break
            else:
                break

        if raw_items:
            latest = raw_items[0]
            price = float(latest["closePrice"].replace(",", ""))
            open_val = float(latest["openPrice"].replace(",", ""))
            high_val = float(latest["highPrice"].replace(",", ""))
            low_val = float(latest["lowPrice"].replace(",", ""))
            change_amt = float(latest["compareToPreviousClosePrice"].replace(",", ""))

            # Adjust sign based on compareToPreviousPrice direction
            cmp_price = latest.get("compareToPreviousPrice", {})
            if isinstance(cmp_price, dict) and cmp_price.get("name") == "FALLING":
                if change_amt > 0:
                    change_amt = -change_amt
            change_pct = float(latest["fluctuationsRatio"].replace(",", ""))
            if change_amt < 0 and change_pct > 0:
                change_pct = -change_pct

            # History in chronological order (up to 200)
            history = [
                {"date": item["localTradedAt"][:10], "value": float(item["closePrice"].replace(",", ""))}
                for item in reversed(raw_items)
            ][-200:]

            meta = INDICATORS_META.get(ticker, {})
            return {
                "ticker": ticker,
                "name": meta.get("name", ticker),
                "price": price,
                "change_amt": change_amt,
                "change_percent": change_pct,
                "open": open_val,
                "high": high_val,
                "low": low_val,
                "close": price,
                "history": history,
                "negative_favorable": meta.get("negative_favorable", False),
                "is_integer_only": ticker in INTEGER_ONLY_TICKERS,
                "is_percent": False,
                "trade_date": latest["localTradedAt"][:10]
            }
    except Exception as e:
        print(f"Error fetching Naver price for {ticker}: {e}")

    # 2순위 폴백: FinanceDataReader (네이버 API 장애 또는 누락 시 KRX 공식 시세로 무결성 보장)
    return fetch_fdr_price(ticker)

def fetch_fdr_price(ticker):
    """
    Fetch price data for Korean stocks and indices via FinanceDataReader as a high-reliability fallback.
    Guarantees no phantom splits or pricing distortion.
    """
    try:
        if ticker == "^KS11":
            fdr_code = "KS11"
        elif ticker == "^KQ11":
            fdr_code = "KQ11"
        elif ticker.endswith(".KS") or ticker.endswith(".KQ"):
            fdr_code = ticker.replace(".KS", "").replace(".KQ", "")
        else:
            return None

        # 최근 1년 (약 250영업일) 데이터 수집
        start_date = (datetime.now() - timedelta(days=365)).strftime("%Y-%m-%d")
        df = fdr.DataReader(fdr_code, start_date)
        if df is not None and not df.empty and len(df) >= 2:
            latest = df.iloc[-1]
            prev = df.iloc[-2]

            price = float(latest["Close"])
            prev_close = float(prev["Close"])
            open_val = float(latest["Open"]) if "Open" in latest and is_valid_num(latest["Open"]) else price
            high_val = float(latest["High"]) if "High" in latest and is_valid_num(latest["High"]) else price
            low_val = float(latest["Low"]) if "Low" in latest and is_valid_num(latest["Low"]) else price

            change_amt = round(price - prev_close, 2)
            change_pct = round((change_amt / prev_close) * 100, 2) if prev_close != 0 else 0.0

            history = [
                {"date": idx.strftime("%Y-%m-%d"), "value": round(float(row["Close"]), 2)}
                for idx, row in df.iterrows()
                if is_valid_num(row.get("Close"))
            ][-200:]

            meta = INDICATORS_META.get(ticker, {})
            return {
                "ticker": ticker,
                "name": meta.get("name", ticker),
                "price": price,
                "change_amt": change_amt,
                "change_percent": change_pct,
                "open": open_val,
                "high": high_val,
                "low": low_val,
                "close": price,
                "history": history,
                "negative_favorable": meta.get("negative_favorable", False),
                "is_integer_only": ticker in INTEGER_ONLY_TICKERS,
                "is_percent": False,
                "trade_date": latest["localTradedAt"][:10]
            }
    except Exception as e:
        print(f"Error fetching FDR price for {ticker}: {e}")
    return None

def compute_kospi_rsi(ks11_item):
    """Dynamically compute 14-day RSI for KOSPI using closing history."""
    if not ks11_item or not ks11_item.get("history"):
        return None
    hist = ks11_item["history"]
    if len(hist) < 15:
        return None
    closes = pd.Series([h["value"] for h in hist], index=[h["date"] for h in hist])
    delta = closes.diff()
    gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
    rs = gain / loss
    rsi_series = (100 - (100 / (1 + rs))).dropna()
    if len(rsi_series) < 2:
        return None
    latest_rsi = round(float(rsi_series.iloc[-1]), 2)
    prev_rsi = round(float(rsi_series.iloc[-2]), 2)
    change_amt = round(latest_rsi - prev_rsi, 2)
    change_pct = round((change_amt / prev_rsi) * 100, 2) if prev_rsi != 0 else 0.0
    rsi_hist = [{"date": d, "value": round(float(v), 2)} for d, v in rsi_series.items()][-200:]
    meta = INDICATORS_META.get("KOSPI_RSI", {})
    return {
        "ticker": "KOSPI_RSI",
        "name": meta.get("name", "KOSPI RSI(14, %)"),
        "price": latest_rsi,
        "change_amt": change_amt,
        "change_percent": change_pct,
        "open": None, "high": None, "low": None, "close": latest_rsi,
        "history": rsi_hist,
        "negative_favorable": meta.get("negative_favorable", False),
        "is_integer_only": False,
        "is_percent": False
    }

def fetch_kospi_trade_value(existing_item=None):
    """
    Fetch KOSPI trading value (단위: 억원).
    1순위: Daum 금융 API (초고속, 무인증, 200거래일 데이터 보장)
    2순위: Naver Mobile API (실시간 integration 당일 거래대금)
    3순위: pykrx / KRX MDC
    4순위: existing_item 폴백
    """
    expected_day = get_latest_expected_trading_day()
    if existing_item and existing_item.get("price") is not None:
        hist = existing_item.get("history", [])
        if hist:
            last_d = str(hist[-1].get("date", "")).split("T")[0]
            if last_d >= expected_day:
                return existing_item

    # 1순위: Daum 금융 API
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://finance.daum.net/"
        }
        url = "https://finance.daum.net/api/market_index/days?page=1&perPage=60&market=KOSPI"
        res = requests.get(url, headers=headers, timeout=4)
        if res.status_code == 200:
            d_json = res.json()
            items = d_json.get("data", [])
            if items and len(items) >= 2:
                sorted_items = sorted(items, key=lambda x: x["date"][:10])
                history_val = [
                    {"date": it["date"][:10], "value": round(float(it["accTradePrice"]) / 100.0, 1)}
                    for it in sorted_items
                    if is_valid_num(it.get("accTradePrice"))
                ]
                if existing_item and existing_item.get("history"):
                    exist_map = {str(h["date"]).split("T")[0]: h["value"] for h in existing_item["history"]}
                    for h in history_val:
                        exist_map[h["date"]] = h["value"]
                    merged_dates = sorted(exist_map.keys())
                    final_history = [{"date": d, "value": exist_map[d]} for d in merged_dates][-200:]
                else:
                    final_history = history_val[-200:]

                latest_val = final_history[-1]["value"]
                prev_val = final_history[-2]["value"] if len(final_history) >= 2 else latest_val
                val_change = round(latest_val - prev_val, 1)
                val_pct = round((val_change / prev_val) * 100, 2) if prev_val != 0 else 0.0

                meta = INDICATORS_META.get("KOSPI_TRADE_VALUE", {})
                res_item = {
                    "ticker": "KOSPI_TRADE_VALUE",
                    "name": meta.get("name", "KOSPI 거래대금 (단위:억원)"),
                    "price": latest_val,
                    "change_amt": val_change,
                    "change_percent": val_pct,
                    "open": None, "high": None, "low": None, "close": latest_val,
                    "history": final_history,
                    "negative_favorable": meta.get("negative_favorable", False),
                    "is_integer_only": True,
                    "is_percent": False,
                    "trade_date": final_history[-1]["date"]
                }
                try:
                    cache_path = os.path.join(os.path.dirname(__file__), "krx_cache.json")
                    if os.path.exists(cache_path):
                        with open(cache_path, "r", encoding="utf-8") as f:
                            c_data = json.load(f)
                        if isinstance(c_data, dict):
                            c_data["kospi_trade_value"] = {
                                "price": latest_val,
                                "changeAmt": val_change,
                                "changePercent": val_pct,
                                "history": [{"date": f"{h['date']}T00:00:00.000Z", "value": h["value"]} for h in final_history]
                            }
                            with open(cache_path, "w", encoding="utf-8") as f:
                                json.dump(c_data, f, indent=2, ensure_ascii=False)
                except Exception:
                    pass
                return res_item
    except Exception as e:
        print(f"Error fetching KOSPI trade value from Daum: {e}")

    # 2순위: Naver Mobile API (실시간 당일 거래대금)
    try:
        url_nav = "https://m.stock.naver.com/api/index/KOSPI/integration"
        r_nav = requests.get(url_nav, headers={"User-Agent": "Mozilla/5.0"}, timeout=3)
        if r_nav.status_code == 200:
            nav_data = r_nav.json()
            for tinfo in nav_data.get("totalInfos", []):
                if tinfo.get("code") == "accumulatedTradingValue":
                    raw_val_str = str(tinfo.get("value", "")).replace(",", "").replace("백만", "").strip()
                    if raw_val_str and is_valid_num(raw_val_str):
                        nav_val_eok = round(float(raw_val_str) / 100.0, 1)
                        expected_d = get_latest_expected_trading_day()
                        hist = list(existing_item.get("history", [])) if existing_item else []
                        if hist:
                            last_d = str(hist[-1].get("date", "")).split("T")[0]
                            if expected_d > last_d:
                                hist.append({"date": expected_d, "value": nav_val_eok})
                            else:
                                hist[-1]["value"] = nav_val_eok
                        else:
                            hist = [{"date": expected_d, "value": nav_val_eok}]

                        prev_v = hist[-2]["value"] if len(hist) >= 2 else nav_val_eok
                        chg_v = round(nav_val_eok - prev_v, 1)
                        chg_pct = round((chg_v / prev_v) * 100, 2) if prev_v != 0 else 0.0

                        meta = INDICATORS_META.get("KOSPI_TRADE_VALUE", {})
                        return {
                            "ticker": "KOSPI_TRADE_VALUE",
                            "name": meta.get("name", "KOSPI 거래대금 (단위:억원)"),
                            "price": nav_val_eok,
                            "change_amt": chg_v,
                            "change_percent": chg_pct,
                            "open": None, "high": None, "low": None, "close": nav_val_eok,
                            "history": hist[-200:],
                            "negative_favorable": meta.get("negative_favorable", False),
                            "is_integer_only": True,
                            "is_percent": False,
                            "trade_date": hist[-1]["date"]
                        }
    except Exception as e_nav:
        print(f"Error fetching KOSPI trade value from Naver: {e_nav}")

    return existing_item

def compute_kospi_adr(existing_item=None):
    """
    Compute 20-day KOSPI ADR (Advance Decline Ratio, %) dynamically.
    Combines SQLite cache DB (market_adr table), local data/adv_dec_history.json,
    and real-time KIS Developers API TR FHPUP02100000 (with Naver mobile fallback).
    Zero direct KRX scraping.
    """
    adr_path = os.path.join(os.path.dirname(__file__), "data", "adv_dec_history.json")
    history_records = []
    if os.path.exists(adr_path):
        try:
            with open(adr_path, "r", encoding="utf-8") as f:
                history_records = json.load(f)
        except Exception:
            history_records = []

    # 0. Sync from SQLite cache DB (market_adr table)
    db_path = get_krx_db_path()
    if db_path.exists():
        try:
            conn = sqlite3.connect(str(db_path), timeout=5)
            cur = conn.cursor()
            cur.execute("""
                SELECT date, advances, declines
                FROM market_adr
                WHERE market = 'KOSPI' AND (advances > 0 OR declines > 0)
                ORDER BY date ASC
            """)
            db_adr_rows = cur.fetchall()
            conn.close()

            hist_dict = {item["date"]: item for item in history_records if "date" in item}
            for row in db_adr_rows:
                d_raw = str(row[0]).strip()
                d_fmt = f"{d_raw[:4]}-{d_raw[4:6]}-{d_raw[6:]}" if len(d_raw) == 8 else d_raw
                adv_cnt = int(row[1])
                dec_cnt = int(row[2])
                hist_dict[d_fmt] = {"date": d_fmt, "adv": adv_cnt, "dec": dec_cnt}
            history_records = sorted(hist_dict.values(), key=lambda x: x["date"])
        except Exception as e:
            print(f"[ADR] DB sync error: {e}")

    rise, fall = 0, 0
    # 1. Try KIS Developers API (Official Securities Quote TR FHPUP02100000)
    try:
        kis_token = get_kis_access_token()
        app_key = os.getenv("KIS_APP_KEY")
        app_secret = os.getenv("KIS_APP_SECRET")
        if kis_token and app_key and app_secret:
            url_kis = "https://openapi.koreainvestment.com:9443/uapi/domestic-stock/v1/quotations/inquire-index-price"
            headers_kis = {
                "content-type": "application/json; charset=utf-8",
                "authorization": f"Bearer {kis_token}",
                "appkey": app_key,
                "appsecret": app_secret,
                "tr_id": "FHPUP02100000",
                "custtype": "P"
            }
            params_kis = {
                "FID_COND_MRKT_DIV_CODE": "U",
                "FID_INPUT_ISCD": "0001"
            }
            r_kis = requests.get(url_kis, headers=headers_kis, params=params_kis, timeout=3)
            if r_kis.status_code == 200:
                k_data = r_kis.json().get("output", {})
                r_cnt = int(k_data.get("ascn_issu_cnt", 0)) + int(k_data.get("uplm_issu_cnt", 0))
                f_cnt = int(k_data.get("down_issu_cnt", 0)) + int(k_data.get("lslm_issu_cnt", 0))
                if r_cnt > 0 or f_cnt > 0:
                    rise, fall = r_cnt, f_cnt
    except Exception as e_kis:
        print(f"[ADR] KIS API breadth fetch error: {e_kis}")

    # 2. Fallback to Naver integration API if KIS was not available
    if rise == 0 and fall == 0:
        try:
            url_nav = "https://m.stock.naver.com/api/index/KOSPI/integration"
            r_nav = requests.get(url_nav, headers={"User-Agent": "Mozilla/5.0"}, timeout=3)
            if r_nav.status_code == 200:
                nav_data = r_nav.json()
                up_down = nav_data.get("upDownStockInfo", {})
                rise = int(up_down.get("riseCount", 0)) + int(up_down.get("upperCount", 0))
                fall = int(up_down.get("fallCount", 0)) + int(up_down.get("lowerCount", 0))
        except Exception as e_nav:
            print(f"[ADR] Naver fallback error: {e_nav}")

    if rise > 0 or fall > 0:
        expected_d = get_latest_expected_trading_day()
        dates_set = {x["date"] for x in history_records}
        if expected_d not in dates_set:
            history_records.append({"date": expected_d, "adv": rise, "dec": fall})
            history_records.sort(key=lambda x: x["date"])
        else:
            for rec in history_records:
                if rec["date"] == expected_d:
                    rec["adv"] = rise
                    rec["dec"] = fall
                    break
        try:
            with open(adr_path, "w", encoding="utf-8") as f_save:
                json.dump(history_records[-250:], f_save, indent=4)
        except Exception:
            pass

    if not history_records or len(history_records) < 20:
        return existing_item

    adr_computed = []
    for i in range(len(history_records)):
        if i < 19:
            continue
        recent_20 = history_records[i-19 : i+1]
        sum_adv = sum(item["adv"] for item in recent_20)
        sum_dec = sum(item["dec"] for item in recent_20)
        val = (sum_adv / sum_dec) * 100 if sum_dec != 0 else 0.0
        adr_computed.append({"date": history_records[i]["date"], "value": round(val, 2)})

    if len(adr_computed) < 2:
        return existing_item

    adr_history = adr_computed[-200:]
    latest_adr = adr_history[-1]["value"]
    prev_adr = adr_history[-2]["value"]
    adr_change = round(latest_adr - prev_adr, 2)
    adr_pct = round((adr_change / prev_adr) * 100, 2) if prev_adr != 0 else 0.0

    meta = INDICATORS_META.get("ADR_INFO", {})
    res_item = {
        "ticker": "ADR_INFO",
        "name": meta.get("name", "KOSPI ADR(20, %)"),
        "price": latest_adr,
        "change_amt": adr_change,
        "change_percent": adr_pct,
        "open": None, "high": None, "low": None, "close": latest_adr,
        "history": adr_history,
        "negative_favorable": meta.get("negative_favorable", False),
        "is_integer_only": False,
        "is_percent": True,
        "trade_date": adr_history[-1]["date"]
    }
    try:
        cache_path = os.path.join(os.path.dirname(__file__), "krx_cache.json")
        if os.path.exists(cache_path):
            with open(cache_path, "r", encoding="utf-8") as f:
                c_data = json.load(f)
            if isinstance(c_data, dict):
                c_data["kospi_adr"] = {
                    "price": latest_adr,
                    "changeAmt": adr_change,
                    "changePercent": adr_pct,
                    "history": [{"date": f"{h['date']}T00:00:00.000Z", "value": h["value"]} for h in adr_history]
                }
                with open(cache_path, "w", encoding="utf-8") as f:
                    json.dump(c_data, f, indent=2, ensure_ascii=False)
    except Exception:
        pass
    return res_item

def fetch_kospi200_futures_direct(existing_item=None, force=False):
    """
    Fetch KOSPI 200 regular futures via KIS Developers API TR FHMIF10000000 (code: 10100)
    with seamless Naver FUT fallback and 200-day historical sparkline.
    """
    expected_day = get_latest_expected_trading_day()
    if not force and existing_item and existing_item.get("price") is not None:
        hist = existing_item.get("history", [])
        if hist:
            last_d = str(hist[-1].get("date", "")).split("T")[0]
            if last_d >= expected_day and len(hist) >= 180:
                return existing_item

    meta = INDICATORS_META.get("KOSPI200_FUTURES", {})
    # 1. Base historical candles from Naver FUT (up to 240 days)
    base_item = fetch_naver_price("KOSPI200_FUTURES")
    base_hist = base_item.get("history", []) if base_item else []

    # 2. Query live quote from KIS Developers API (FHMIF10000000)
    kis_quote = None
    try:
        token = get_kis_access_token()
        app_key = os.getenv("KIS_APP_KEY")
        app_secret = os.getenv("KIS_APP_SECRET")
        if token and app_key and app_secret:
            url = "https://openapi.koreainvestment.com:9443/uapi/domestic-futureoption/v1/quotations/inquire-price"
            headers = {
                "content-type": "application/json; charset=utf-8",
                "authorization": f"Bearer {token}",
                "appkey": app_key,
                "appsecret": app_secret,
                "tr_id": "FHMIF10000000",
                "custtype": "P"
            }
            params = {
                "FID_COND_MRKT_DIV_CODE": "F",
                "FID_INPUT_ISCD": "10100"
            }
            r = requests.get(url, headers=headers, params=params, timeout=4)
            if r.status_code == 200:
                out = r.json().get("output1", {})
                if out and out.get("futs_prpr"):
                    kis_quote = {
                        "price": float(out.get("futs_prpr")),
                        "change_amt": float(out.get("futs_prdy_vrss", 0)),
                        "change_pct": float(out.get("futs_prdy_ctrt", 0)),
                        "open": float(out.get("futs_oprc", out.get("futs_prpr"))),
                        "high": float(out.get("futs_hgpr", out.get("futs_prpr"))),
                        "low": float(out.get("futs_lwpr", out.get("futs_prpr"))),
                        "close": float(out.get("futs_prpr")),
                    }
    except Exception as e_kis:
        print(f"[KOSPI200 Futures] KIS API error: {e_kis}")

    # If KIS quote obtained, merge with base history
    if kis_quote:
        price = kis_quote["price"]
        chg_amt = kis_quote["change_amt"]
        chg_pct = kis_quote["change_pct"]
        open_p = kis_quote["open"]
        high_p = kis_quote["high"]
        low_p = kis_quote["low"]
        close_p = kis_quote["close"]

        hist_map = {str(h["date"])[:10]: h["value"] for h in base_hist}
        hist_map[expected_day] = price
        sorted_dates = sorted(hist_map.keys())
        final_hist = [{"date": d, "value": hist_map[d]} for d in sorted_dates][-200:]
        trade_date = expected_day
    elif base_item:
        return base_item
    elif existing_item:
        return existing_item
    else:
        return None

    res_item = {
        "ticker": "KOSPI200_FUTURES",
        "name": meta.get("name", "KOSPI200 선물 지수"),
        "price": price,
        "change_amt": chg_amt,
        "change_percent": chg_pct,
        "open": open_p,
        "high": high_p,
        "low": low_p,
        "close": close_p,
        "history": final_hist,
        "negative_favorable": meta.get("negative_favorable", False),
        "is_integer_only": False,
        "is_percent": False,
        "trade_date": trade_date
    }

    try:
        cache_path = os.path.join(os.path.dirname(__file__), "krx_cache.json")
        if os.path.exists(cache_path):
            with open(cache_path, "r", encoding="utf-8") as f:
                c_data = json.load(f)
            if isinstance(c_data, dict):
                c_data["kospi200_futures"] = {
                    "price": price,
                    "changeAmt": chg_amt,
                    "changePercent": chg_pct,
                    "open": open_p, "high": high_p, "low": low_p, "close": close_p,
                    "history": [{"date": f"{h['date'][:10]}T00:00:00.000Z", "value": h["value"]} for h in final_hist]
                }
                with open(cache_path, "w", encoding="utf-8") as f:
                    json.dump(c_data, f, indent=2, ensure_ascii=False)
    except Exception:
        pass

    return res_item

def fetch_vkospi_direct(existing_item=None, force=False):
    """
    Fetch VKOSPI from SQLite cache DB (krx_market_cache.db) with local krx_cache.json fallback.
    Zero direct KRX scraping.
    """
    # Read local cache for base history
    cache_path = os.path.join(os.path.dirname(__file__), "krx_cache.json")
    old_cache = {}
    if os.path.exists(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                old_cache = json.load(f)
        except Exception:
            pass

    # 1. Query SQLite cache DB
    db_path = get_krx_db_path()
    db_rows = []
    has_ohlc_cols = False
    if db_path.exists():
        try:
            conn = sqlite3.connect(str(db_path), timeout=5)
            cur = conn.cursor()
            cols = {r[1] for r in cur.execute("PRAGMA table_info(index_fundamentals)").fetchall()}
            has_ohlc_cols = {"open", "high", "low"}.issubset(cols)
            if has_ohlc_cols:
                cur.execute("""
                    SELECT date, open, high, low, close
                    FROM index_fundamentals
                    WHERE ticker = 'VKOSPI' AND close > 0
                    ORDER BY date ASC
                """)
            else:
                cur.execute("""
                    SELECT date, close
                    FROM index_fundamentals
                    WHERE ticker = 'VKOSPI' AND close > 0
                    ORDER BY date ASC
                """)
            db_rows = cur.fetchall()
            conn.close()
        except Exception as e:
            print(f"[VKOSPI] SQLite DB query notice: {e}")

    cache_hist = old_cache.get("vkospi", {}).get("history", [])
    base_hist = (existing_item.get("history") if existing_item and existing_item.get("history") else cache_hist) or []
    hist_map = {str(h["date"]).split("T")[0]: float(h["value"]) for h in base_hist if "date" in h and "value" in h}
    ohlc_map = {}

    for row in db_rows:
        d_raw = str(row[0]).strip()
        d_fmt = f"{d_raw[:4]}-{d_raw[4:6]}-{d_raw[6:]}" if len(d_raw) == 8 else d_raw
        if has_ohlc_cols:
            close_v = round(float(row[4]), 2)
            open_v = round(float(row[1]), 2) if row[1] and float(row[1]) > 0 else close_v
            high_v = round(float(row[2]), 2) if row[2] and float(row[2]) > 0 else close_v
            low_v = round(float(row[3]), 2) if row[3] and float(row[3]) > 0 else close_v
            hist_map[d_fmt] = close_v
            ohlc_map[d_fmt] = (open_v, high_v, low_v, close_v)
        else:
            hist_map[d_fmt] = round(float(row[1]), 2)

    if hist_map:
        sorted_dates = sorted(hist_map.keys())
        final_hist = [{"date": d, "value": hist_map[d]} for d in sorted_dates][-200:]
        latest_date = final_hist[-1]["date"]
        price = final_hist[-1]["value"]
        prev_price = final_hist[-2]["value"] if len(final_hist) >= 2 else price
        change = round(price - prev_price, 2)
        pct = round((change / prev_price) * 100, 2) if prev_price != 0 else 0.0

        if latest_date in ohlc_map:
            open_p, high_p, low_p, close_p = ohlc_map[latest_date]
        else:
            cached_vk_meta = old_cache.get("vkospi", {})
            cached_last_d = str(cache_hist[-1]["date"]).split("T")[0] if cache_hist else ""
            if cached_last_d == latest_date and cached_vk_meta.get("open"):
                open_p = round(float(cached_vk_meta.get("open", price)), 2)
                high_p = round(float(cached_vk_meta.get("high", price)), 2)
                low_p = round(float(cached_vk_meta.get("low", price)), 2)
                close_p = price
            else:
                open_p = high_p = low_p = close_p = price

        meta = INDICATORS_META.get("VKOSPI", {})
        result_item = {
            "ticker": "VKOSPI",
            "name": meta.get("name", "KOSPI200 변동성지수"),
            "price": price,
            "change_amt": change,
            "change_percent": pct,
            "open": open_p,
            "high": high_p,
            "low": low_p,
            "close": close_p,
            "history": final_hist,
            "negative_favorable": meta.get("negative_favorable", True),
            "is_integer_only": False,
            "is_percent": False,
            "trade_date": latest_date
        }

        update_krx_cache_json({
            "vkospi": {
                "price": price,
                "changeAmt": change,
                "changePercent": pct,
                "open": open_p,
                "high": high_p,
                "low": low_p,
                "close": close_p,
                "history": [{"date": f"{h['date']}T00:00:00.000Z", "value": h["value"]} for h in final_hist]
            }
        })
        return result_item

    if existing_item and existing_item.get("price") is not None:
        return existing_item

    cached_vk = old_cache.get("vkospi")
    if cached_vk and cached_vk.get("history"):
        hist = cached_vk["history"]
        last_val = hist[-1]["value"]
        prev_val = hist[-2]["value"] if len(hist) >= 2 else last_val
        chg = cached_vk.get("changeAmt", round(last_val - prev_val, 2))
        pct = cached_vk.get("changePercent", round((chg / prev_val) * 100, 2) if prev_val != 0 else 0.0)
        meta = INDICATORS_META.get("VKOSPI", {})
        return {
            "ticker": "VKOSPI",
            "name": meta.get("name", "KOSPI200 변동성지수"),
            "price": last_val,
            "change_amt": chg,
            "change_percent": pct,
            "open": cached_vk.get("open", last_val),
            "high": cached_vk.get("high", last_val),
            "low": cached_vk.get("low", last_val),
            "close": last_val,
            "history": [{"date": str(h["date"])[:10], "value": h["value"]} for h in hist][-200:],
            "negative_favorable": meta.get("negative_favorable", True),
            "is_integer_only": False,
            "is_percent": False,
            "trade_date": str(hist[-1]["date"])[:10]
        }
    return None

def fetch_fundamentals_direct(existing_per=None, existing_pbr=None, force=False):
    """
    Fetch KOSPI PER and PBR from SQLite cache DB (krx_market_cache.db) with local krx_cache.json fallback.
    Zero direct KRX scraping.
    """
    cache_path = os.path.join(os.path.dirname(__file__), "krx_cache.json")
    old_cache = {}
    if os.path.exists(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                old_cache = json.load(f)
        except Exception:
            pass

    # 1. Query SQLite cache DB
    db_path = get_krx_db_path()
    db_rows = []
    if db_path.exists():
        try:
            conn = sqlite3.connect(str(db_path), timeout=5)
            cur = conn.cursor()
            cur.execute("""
                SELECT date, per, pbr
                FROM index_fundamentals
                WHERE ticker = '1001' AND (per > 0 OR pbr > 0)
                ORDER BY date ASC
            """)
            db_rows = cur.fetchall()
            conn.close()
        except Exception as e:
            print(f"[Fundamentals Direct] SQLite DB query notice: {e}")

    results = {}
    cache_updates = {}

    for key, ticker in [("per", "KOSPI_PER"), ("pbr", "KOSPI_PBR")]:
        old_hist = old_cache.get(key, {}).get("history", [])
        base_hist = (existing_per.get("history") if key == "per" and existing_per and existing_per.get("history") else None) or \
                    (existing_pbr.get("history") if key == "pbr" and existing_pbr and existing_pbr.get("history") else None) or old_hist
        hist_map = {str(h['date'])[:10]: float(h['value']) for h in base_hist if 'date' in h and 'value' in h}

        col_idx = 1 if key == "per" else 2
        for row in db_rows:
            d_raw = str(row[0]).strip()
            d_fmt = f"{d_raw[:4]}-{d_raw[4:6]}-{d_raw[6:]}" if len(d_raw) == 8 else d_raw
            val = float(row[col_idx])
            if val > 0:
                hist_map[d_fmt] = round(val, 2)

        if hist_map:
            merged_dates = sorted(hist_map.keys())
            final_history = [{"date": format_iso_date(d), "value": hist_map[d]} for d in merged_dates][-200:]
            latest_val = final_history[-1]['value']
            prev_val = final_history[-2]['value'] if len(final_history) >= 2 else latest_val
            chg = round(latest_val - prev_val, 2)
            pct = round((chg / prev_val) * 100, 2) if prev_val != 0 else 0.0

            meta = INDICATORS_META.get(ticker, {})
            results[ticker] = {
                "ticker": ticker,
                "name": meta.get("name", ticker),
                "price": latest_val,
                "change_amt": chg,
                "change_percent": pct,
                "open": None, "high": None, "low": None, "close": latest_val,
                "history": final_history,
                "negative_favorable": meta.get("negative_favorable", False),
                "is_integer_only": False,
                "is_percent": False,
                "trade_date": merged_dates[-1]
            }
            cache_updates[key] = {
                "price": latest_val,
                "changeAmt": chg,
                "changePercent": pct,
                "history": final_history
            }

    if cache_updates:
        update_krx_cache_json(cache_updates)

    if results:
        return results

    fallback = {}
    if existing_per: fallback["KOSPI_PER"] = existing_per
    if existing_pbr: fallback["KOSPI_PBR"] = existing_pbr
    return fallback

def _load_kofia_funds_from_db():
    """중앙 SQLite 캐시 DB(krx_market_cache.db)의 kofia_market_funds 테이블에서 증시자금 이력 로드."""
    db_path = get_krx_db_path()
    if not db_path.exists():
        return []
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        cur = conn.execute(
            "SELECT date, deposit_eok, credit_eok, credit_ratio, liquidation_eok, source "
            "FROM kofia_market_funds ORDER BY date ASC"
        )
        rows = [dict(r) for r in cur.fetchall()]
        conn.close()
        return rows
    except Exception as e:
        print(f"[KOFIA DB] Read warning: {e}")
        return []


def _save_kofia_funds_to_db(rows_to_save: list, source: str = "KOFIA"):
    """증시자금 데이터를 중앙 SQLite DB에 저장 (KOFIA 공식 데이터는 NAVER로 덮어쓰지 않도록 보호)."""
    db_path = get_krx_db_path()
    if not db_path.exists() or not rows_to_save:
        return
    try:
        now_str = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        with conn:
            conn.execute("""
            CREATE TABLE IF NOT EXISTS kofia_market_funds (
                date TEXT PRIMARY KEY,
                deposit_eok REAL,
                credit_eok REAL,
                credit_ratio REAL,
                liquidation_eok REAL,
                source TEXT DEFAULT 'KOFIA',
                updated_at TEXT
            );
            """)
            for r in rows_to_save:
                d = r["date"]
                cur = conn.execute("SELECT source, liquidation_eok FROM kofia_market_funds WHERE date = ?", (d,))
                ex = cur.fetchone()
                if source == "NAVER" and ex and ex[0] == "KOFIA":
                    continue
                dep = r.get("deposit_eok")
                cred = r.get("credit_eok")
                liq = r.get("liquidation_eok")
                if liq is None and ex:
                    liq = ex[1]
                ratio = round((cred / dep) * 100.0, 2) if (dep and dep > 0 and cred is not None) else None
                conn.execute("""
                INSERT OR REPLACE INTO kofia_market_funds
                    (date, deposit_eok, credit_eok, credit_ratio, liquidation_eok, source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (d, dep, cred, ratio, liq, source, now_str))
        conn.close()
    except Exception as e:
        print(f"[KOFIA DB] Save warning: {e}")


def _fetch_naver_trend_deposit(page_size: int = 20):
    """오라클 서버에서도 차단 없이 0.2초 내 동작하는 네이버 증권 증시자금동향 API 조회."""
    try:
        url = f"https://stock.naver.com/api/domestic/market/trendDeposit?page=1&pageSize={page_size}"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://stock.naver.com/market/stock/kr/deposit",
        }
        resp = requests.get(url, headers=headers, timeout=6)
        if resp.status_code != 200:
            return []
        rows = []
        for it in resp.json().get("content", []):
            raw_d = str(it.get("bizdate", "")).strip()
            if len(raw_d) != 8:
                continue
            d_fmt = f"{raw_d[:4]}-{raw_d[4:6]}-{raw_d[6:8]}"
            dep = round(float(str(it.get("customerDeposit", 0)).replace(",", "")), 2)
            cred = round(float(str(it.get("creditLoan", 0)).replace(",", "")), 2)
            if dep > 0:
                rows.append({"date": d_fmt, "deposit_eok": dep, "credit_eok": cred, "liquidation_eok": None})
        return rows
    except Exception as e:
        print(f"[KOFIA] Naver trendDeposit fallback error: {e}")
        return []


def fetch_kofia_stats_direct(existing_dep=None, existing_cred=None, existing_liq=None, force=False):
    """
    Fetch Customer Deposits, Credit Balance, and Margin Call.
    - 1순위: 중앙 SQLite 캐시 DB(kofia_market_funds) 공동 활용 (01·03 앱 100% 동일 데이터)
    - 오라클 서버 환경: 방화벽 차단된 freesis.kofia.or.kr 직접 호출 원천 제거 (15초 타임아웃 제거),
      미갱신 시 네이버 증권 trendDeposit API(0.2초)로 무중단 보완 (KOFIA 공식행 보호).
    - 로컬 PC 환경: DB 미갱신 또는 강제 새로고침 시 KOFIA FreeSIS 공식 3종 직접 수집 후 DB 반영.
    """
    expected_kofia_day = get_latest_expected_kofia_date()
    is_oracle_server = os.path.exists("/home/ubuntu/apps")

    try:
        # 1. 중앙 SQLite DB에서 기존 이력 로드
        db_rows = _load_kofia_funds_from_db()
        db_latest_date = db_rows[-1]["date"] if db_rows else ""
        db_latest_source = db_rows[-1].get("source", "") if db_rows else ""

        need_refresh = force or (not db_rows) or (db_latest_date < expected_kofia_day)
        # 로컬 PC에서는 최신 행이 NAVER 임시값일 경우 KOFIA 공식 3종으로 즉시 보정
        if (not is_oracle_server) and db_latest_source == "NAVER":
            need_refresh = True

        if need_refresh:
            if is_oracle_server:
                # 오라클 서버: 차단된 KOFIA 직접 호출 생략 -> 네이버 trendDeposit으로 0.2초 안전 보완
                nav_rows = _fetch_naver_trend_deposit(page_size=20)
                if nav_rows:
                    _save_kofia_funds_to_db(nav_rows, source="NAVER")
                    db_rows = _load_kofia_funds_from_db()
            else:
                # 로컬 PC(한국 IP): KOFIA FreeSIS 공식 3종 직접 조회
                today_k = datetime.now(KST)
                start_date_k = (today_k - timedelta(days=30)).strftime("%Y%m%d")
                end_date_k = (today_k + timedelta(days=1)).strftime("%Y%m%d")
                deposit_map, credit_map = fetch_kofia_deposits_credit(start_date_k, end_date_k)
                liq_map = fetch_kofia_liquidation(start_date_k, end_date_k)
                common_dates = sorted(set(deposit_map.keys()) | set(credit_map.keys()) | set(liq_map.keys()))
                fresh_rows = [
                    {
                        "date": d_str,
                        "deposit_eok": deposit_map.get(d_str),
                        "credit_eok": credit_map.get(d_str),
                        "liquidation_eok": liq_map.get(d_str),
                    }
                    for d_str in common_dates
                ]
                if fresh_rows:
                    _save_kofia_funds_to_db(fresh_rows, source="KOFIA")
                    db_rows = _load_kofia_funds_from_db()

        # 2. DB 이력 + 로컬 JSON 폴백 병합
        dep_path = get_data_path("deposits_history.json")
        liq_path = get_data_path("liquidation_history.json")

        hist_map = {}
        if os.path.exists(dep_path):
            try:
                with open(dep_path, "r", encoding="utf-8") as f:
                    for item in json.load(f):
                        if item.get("date") and item.get("deposit") is not None and item.get("credit") is not None:
                            hist_map[item["date"]] = {"date": item["date"], "deposit": float(item["deposit"]), "credit": float(item["credit"])}
            except Exception:
                pass

        hist_map_liq = {}
        if os.path.exists(liq_path):
            try:
                with open(liq_path, "r", encoding="utf-8") as f:
                    for item in json.load(f):
                        if item.get("date") and item.get("liquidation") is not None:
                            hist_map_liq[item["date"]] = float(item["liquidation"])
            except Exception:
                pass

        # 중앙 DB 데이터를 최우선으로 병합
        for r in db_rows:
            d = r["date"]
            if r.get("deposit_eok") is not None and r.get("credit_eok") is not None:
                hist_map[d] = {"date": d, "deposit": float(r["deposit_eok"]), "credit": float(r["credit_eok"])}
            if r.get("liquidation_eok") is not None:
                hist_map_liq[d] = float(r["liquidation_eok"])

        new_dep_history = sorted(hist_map.values(), key=lambda x: x["date"])[-250:]
        new_liq_history = [{"date": d, "liquidation": v} for d, v in sorted(hist_map_liq.items())][-250:]

        # 로컬 JSON 캐시도 최신화 유지
        try:
            if new_dep_history:
                with open(dep_path, "w", encoding="utf-8") as f:
                    json.dump(new_dep_history, f, indent=4)
            if new_liq_history:
                with open(liq_path, "w", encoding="utf-8") as f:
                    json.dump(new_liq_history, f, indent=4)
        except Exception:
            pass

        results = {}
        cache_updates = {}
        if len(new_dep_history) >= 2:
            dep_200 = new_dep_history[-200:]
            latest_dep = round(float(dep_200[-1]['deposit']), 2)
            prev_dep = round(float(dep_200[-2]['deposit']), 2)
            chg_dep = round(latest_dep - prev_dep, 2)
            pct_dep = round((chg_dep / prev_dep) * 100, 2) if prev_dep != 0 else 0.0
            results["CUSTOMER_DEPOSITS"] = {
                "ticker": "CUSTOMER_DEPOSITS",
                "name": INDICATORS_META.get("CUSTOMER_DEPOSITS", {}).get("name", "고객예탁금 (단위:억원)"),
                "price": latest_dep, "change_amt": chg_dep, "change_percent": pct_dep,
                "open": None, "high": None, "low": None, "close": latest_dep,
                "history": [{"date": format_iso_date(x['date']), "value": round(float(x['deposit']), 2)} for x in dep_200],
                "negative_favorable": False, "is_integer_only": True, "is_percent": False,
                "trade_date": dep_200[-1]['date']
            }
            cache_updates["customer_deposits"] = {
                "price": latest_dep, "changeAmt": chg_dep, "changePercent": pct_dep,
                "history": [{"date": format_iso_date(x['date']), "value": round(float(x['deposit']), 2)} for x in dep_200]
            }

            latest_cred = round(float(dep_200[-1]['credit']), 2)
            prev_cred = round(float(dep_200[-2]['credit']), 2)
            chg_cred = round(latest_cred - prev_cred, 2)
            pct_cred = round((chg_cred / prev_cred) * 100, 2) if prev_cred != 0 else 0.0
            results["CREDIT_BALANCE"] = {
                "ticker": "CREDIT_BALANCE",
                "name": INDICATORS_META.get("CREDIT_BALANCE", {}).get("name", "신용공여 잔고 (단위:억원)"),
                "price": latest_cred, "change_amt": chg_cred, "change_percent": pct_cred,
                "open": None, "high": None, "low": None, "close": latest_cred,
                "history": [{"date": format_iso_date(x['date']), "value": round(float(x['credit']), 2)} for x in dep_200],
                "negative_favorable": False, "is_integer_only": True, "is_percent": False,
                "trade_date": dep_200[-1]['date']
            }
            cache_updates["credit_balance"] = {
                "price": latest_cred, "changeAmt": chg_cred, "changePercent": pct_cred,
                "history": [{"date": format_iso_date(x['date']), "value": round(float(x['credit']), 2)} for x in dep_200]
            }

        if len(new_liq_history) >= 2:
            liq_200 = new_liq_history[-200:]
            latest_liq = round(float(liq_200[-1]['liquidation']), 2)
            prev_liq = round(float(liq_200[-2]['liquidation']), 2)
            chg_liq = round(latest_liq - prev_liq, 2)
            pct_liq = round((chg_liq / prev_liq) * 100, 2) if prev_liq != 0 else 0.0
            results["MARGIN_CALL"] = {
                "ticker": "MARGIN_CALL",
                "name": INDICATORS_META.get("MARGIN_CALL", {}).get("name", "반대매매금액 (단위:억원)"),
                "price": latest_liq, "change_amt": chg_liq, "change_percent": pct_liq,
                "open": None, "high": None, "low": None, "close": latest_liq,
                "history": [{"date": format_iso_date(x['date']), "value": round(float(x['liquidation']), 2)} for x in liq_200],
                "negative_favorable": True, "is_integer_only": True, "is_percent": False,
                "trade_date": liq_200[-1]['date']
            }
            cache_updates["margin_call"] = {
                "price": latest_liq, "changeAmt": chg_liq, "changePercent": pct_liq,
                "history": [{"date": format_iso_date(x['date']), "value": round(float(x['liquidation']), 2)} for x in liq_200]
            }

        if cache_updates:
            update_krx_cache_json(cache_updates)

        return results
    except Exception as e:
        print(f"Error in fetch_kofia_stats_direct: {e}")
        fallback = {}
        if existing_dep: fallback["CUSTOMER_DEPOSITS"] = existing_dep
        if existing_cred: fallback["CREDIT_BALANCE"] = existing_cred
        if existing_liq: fallback["MARGIN_CALL"] = existing_liq
        return fallback


def get_kis_access_token():
    """
    공용 KIS 토큰(kis_token.json)을 우선 조회하여 불필요한 신규 발급 요청을 원천적으로 0건으로 유지합니다.
    - 1순위: 오라클 서버 공용 경로 (/home/ubuntu/apps/kis_token.json)
    - 2순위: 로컬 PC 공용 경로 (D:\\AI Investing\\00 API Key\\kis_token.json)
    - 3순위: 앱 내부 로컬 경로 (data/kis_token.json)
    - 유효한 토큰이 있을 경우 즉시 반환 (유효기간 60초 여유 확인)
    """
    import time as _t
    now_ts = _t.time()

    # 후보 경로 탐색
    script_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = []

    # 1. 환경변수 지정 경로
    if os.getenv("KIS_TOKEN_FILE"):
        candidates.append(os.getenv("KIS_TOKEN_FILE"))

    # 2. 오라클 서버 공용 경로
    candidates.append("/home/ubuntu/apps/kis_token.json")

    # 3. 로컬 PC 공용 경로
    parent_dir = os.path.dirname(script_dir)
    candidates.append(os.path.join(parent_dir, "00 API Key", "kis_token.json"))
    candidates.append(r"D:\AI Investing\00 API Key\kis_token.json")

    # 4. 앱 내부 data 폴더 경로 (폴백)
    candidates.append(os.path.join(script_dir, "data", "kis_token.json"))

    for token_file in candidates:
        if os.path.exists(token_file):
            try:
                with open(token_file, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                if cached.get("access_token") and cached.get("expires_at", 0) > now_ts + 60:
                    return cached["access_token"]
            except Exception as e:
                print(f"[KIS] Token cache read error from {token_file}: {e}")

    # 공용 토큰 파일 부재 시 독자 발급하지 않고 None 반환 (Zero Standalone Issuance 원칙 준수)
    print("[KIS] Warning: 유효한 공용 KIS 토큰(kis_token.json)을 찾을 수 없습니다. (독자 발급 원천 차단됨)")
    return None


def fetch_kis_future_quote():
    """Fetch domestic futures quotation from KIS Developers API."""
    token = get_kis_access_token()
    if not token:
        return None
    try:
        app_key = os.getenv("KIS_APP_KEY")
        app_secret = os.getenv("KIS_APP_SECRET")
        if not app_key or not app_secret:
            try:
                import streamlit as _st
                if hasattr(_st, "secrets"):
                    app_key = app_key or _st.secrets.get("KIS_APP_KEY")
                    app_secret = app_secret or _st.secrets.get("KIS_APP_SECRET")
            except Exception:
                pass
        headers = {
            "content-type": "application/json; charset=utf-8",
            "authorization": f"Bearer {token}",
            "appkey": app_key,
            "appsecret": app_secret,
            "tr_id": "FHMIF10000000"
        }
        params = {
            "FID_COND_MRKT_DIV_CODE": "F",
            "FID_INPUT_ISCD": "10100"
        }
        r = requests.get(
            "https://openapi.koreainvestment.com:9443/uapi/domestic-futureoption/v1/quotations/inquire-price",
            headers=headers,
            params=params,
            timeout=5
        )
        if r.status_code == 200:
            data = r.json()
            out = data.get("output1", {})
            prpr = float(out.get("futs_prpr", 0) or 0)
            if prpr > 0:
                oprc = float(out.get("futs_oprc", 0) or prpr)
                hgpr = float(out.get("futs_hgpr", 0) or prpr)
                lwpr = float(out.get("futs_lwpr", 0) or prpr)
                clpr = float(out.get("futs_prdy_clpr", 0) or prpr)
                diff = float(out.get("futs_prdy_vrss", 0) or 0)
                rate = float(out.get("futs_prdy_ctrt", 0) or 0)
                return {
                    "price": prpr,
                    "open": oprc if oprc > 0 else prpr,
                    "high": hgpr if hgpr > 0 else prpr,
                    "low": lwpr if lwpr > 0 else prpr,
                    "close": prpr,
                    "prev_close": clpr,
                    "change": diff,
                    "change_pct": rate,
                    "source": "KIS"
                }
    except Exception as e:
        print(f"[KIS] Quote fetch error: {e}")
    return None


def fetch_prekospi_night_session():
    """Fetch live/most recent KRX KOSPI200 Night Futures session data from PreKOSPI."""
    try:
        url = "https://www.prekospi.com"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
        }
        resp = requests.get(url, headers=headers, timeout=5)
        if resp.status_code != 200:
            return None
        text = resp.text

        start = text.find(r'\"futures\":')
        if start == -1:
            return None

        sub = text[start + len(r'\"futures\":'):]
        sub_unescaped = sub.replace(r'\"', '"').replace(r'\\', '\\')

        dec = json.JSONDecoder()
        obj, _ = dec.raw_decode(sub_unescaped)

        price = float(obj.get("price", 0))
        if price <= 0:
            return None

        open_p = float(obj.get("open", price))
        high_p = float(obj.get("high", price))
        low_p = float(obj.get("low", price))
        volume = int(obj.get("volume", 0) or 0)
        symbol = str(obj.get("symbol", "") or "")

        sess = obj.get("session", {}) or {}
        is_open = bool(sess.get("isOpen", False))
        day_close = float(sess.get("dayClose", 0)) or float(obj.get("prevClose", price))

        if day_close > 0:
            change_amt = round(price - day_close, 2)
            change_pct = round((change_amt / day_close) * 100, 2)
        else:
            change_amt = round(price - open_p, 2)
            change_pct = round((change_amt / open_p) * 100, 2) if open_p else 0.0

        kst = timezone(timedelta(hours=9))
        if sess.get("end"):
            trade_date = datetime.fromtimestamp(sess["end"], kst).strftime("%Y-%m-%d")
        else:
            now_kst = datetime.now(kst)
            if now_kst.hour < 18:
                trade_date = now_kst.strftime("%Y-%m-%d")
            else:
                trade_date = (now_kst + timedelta(days=1)).strftime("%Y-%m-%d")

        return {
            "price": price,
            "open": open_p,
            "high": high_p,
            "low": low_p,
            "close": price,
            "day_close": day_close,
            "change_amt": change_amt,
            "change_percent": change_pct,
            "volume": volume,
            "symbol": symbol,
            "is_open": is_open,
            "trade_date": trade_date,
            "source": "KRX_NIGHT"
        }
    except Exception as e:
        print(f"[KOSPI200_NIGHT] PreKOSPI fetch error: {e}")
        return None


def _is_krx_night_market_open(now_kst=None) -> bool:
    """KRX 야간선물 개장 시간 여부 (평일 18:00 ~ 익일 06:02 KST)."""
    if now_kst is None:
        now_kst = datetime.now(KST)
    wd = now_kst.weekday()  # 0=Mon .. 6=Sun
    h, m = now_kst.hour, now_kst.minute
    if wd in (0, 1, 2, 3, 4) and h >= 18:
        return True
    if wd in (1, 2, 3, 4, 5) and (h < 6 or (h == 6 and m < 2)):
        return True
    return False


def _get_expected_closed_night_date(now_kst=None) -> str:
    """야간선물 휴장 구간에서 중앙 DB에 있어야 할 최신 마감 세션의 종료일(YYYY-MM-DD, 화~토)."""
    if now_kst is None:
        now_kst = datetime.now(KST)
    wd = now_kst.weekday()  # 0=Mon .. 6=Sun
    if wd in (1, 2, 3, 4, 5):  # Tue~Sat (after 06:02)
        return now_kst.strftime("%Y-%m-%d")
    if wd == 6:  # Sun -> Sat
        return (now_kst - timedelta(days=1)).strftime("%Y-%m-%d")
    # Mon (< 18:00) -> Sat
    return (now_kst - timedelta(days=2)).strftime("%Y-%m-%d")


def _load_night_futures_from_db():
    """중앙 SQLite 캐시 DB(krx_market_cache.db)에서 KOSPI200 야간선물 이력(최대 200일) 및 최신 확정 행 로드."""
    db_path = get_krx_db_path()
    if not db_path.exists():
        return [], None
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        cur = conn.execute(
            "SELECT trade_date, symbol, open, high, low, close, day_close, change_amt, change_pct, volume, is_final, source "
            "FROM kospi200_night_futures ORDER BY trade_date ASC"
        )
        rows = [dict(r) for r in cur.fetchall()]
        conn.close()
        if not rows:
            return [], None
        final_rows = [r for r in rows if r.get("is_final") == 1]
        base_rows = final_rows if final_rows else rows
        history = [{"date": r["trade_date"], "value": round(float(r["close"]), 2)} for r in base_rows][-200:]
        latest_final = final_rows[-1] if final_rows else rows[-1]
        return history, latest_final
    except Exception as e:
        print(f"[KOSPI200_NIGHT] DB read warning: {e}")
        return [], None


def _save_night_futures_to_db(item: dict, is_final: int = 1):
    """확정 마감된 야간선물 데이터를 중앙 DB에 자가 치유(Self-Healing) 저장."""
    db_path = get_krx_db_path()
    if not db_path.exists():
        return
    try:
        now_str = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        with conn:
            conn.execute("""
            CREATE TABLE IF NOT EXISTS kospi200_night_futures (
                trade_date TEXT PRIMARY KEY,
                symbol TEXT,
                open REAL,
                high REAL,
                low REAL,
                close REAL NOT NULL,
                day_close REAL,
                change_amt REAL,
                change_pct REAL,
                volume INTEGER DEFAULT 0,
                is_final INTEGER DEFAULT 0,
                source TEXT DEFAULT 'PREKOSPI',
                updated_at TEXT
            );
            """)
            # 이미 확정된 행을 장중 임시값으로 덮어쓰지 않음
            if is_final == 0:
                cur = conn.execute("SELECT is_final FROM kospi200_night_futures WHERE trade_date = ?", (item["trade_date"],))
                ex = cur.fetchone()
                if ex and ex[0] == 1:
                    conn.close()
                    return
            conn.execute("""
            INSERT OR REPLACE INTO kospi200_night_futures
                (trade_date, symbol, open, high, low, close, day_close, change_amt, change_pct, volume, is_final, source, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                item["trade_date"],
                item.get("symbol", ""),
                round(float(item.get("open", item["price"])), 2),
                round(float(item.get("high", item["price"])), 2),
                round(float(item.get("low", item["price"])), 2),
                round(float(item["price"]), 2),
                round(float(item.get("day_close", 0.0)), 2),
                round(float(item.get("change_amt", 0.0)), 2),
                round(float(item.get("change_percent", 0.0)), 2),
                int(item.get("volume", 0) or 0),
                int(is_final),
                item.get("source", "PREKOSPI"),
                now_str
            ))
        conn.close()
    except Exception as e:
        print(f"[KOSPI200_NIGHT] DB save warning: {e}")


def fetch_kospi200_night_direct(existing_item=None, futures_item=None, force=False):
    """
    Fetch reliable KOSPI200 Night Futures data with OHLC candle integrity.
    - Closed window (화~토 06:02~18:00, 주말): 중앙 SQLite DB(krx_market_cache.db)의 확정 종가를
      외부 호출 0건으로 0.01초 즉시 반환 (07 BeforeSunrise와 100% 동일 데이터 공유).
    - Open window (평일 18:00~익일 06:02): 실시간 PreKOSPI 피드 조회 후 중앙 DB 확정 이력과 결합.
    """
    now_kst = datetime.now(KST)
    is_market_open = _is_krx_night_market_open(now_kst)
    meta = INDICATORS_META.get("KOSPI200_NIGHT", {})

    # 1. Load finalized history from central SQLite DB (fallback to local JSON)
    history, db_latest = _load_night_futures_from_db()
    night_path = os.path.join(os.path.dirname(__file__), "data", "kospif_ngt_history.json")

    if not history and os.path.exists(night_path):
        try:
            with open(night_path, "r", encoding="utf-8") as f:
                raw_file_hist = json.load(f)
                for item in raw_file_hist:
                    d = item.get("date")
                    p = item.get("price")
                    if d and p is not None:
                        history.append({"date": d, "value": round(float(p), 2)})
        except Exception as e:
            print(f"[KOSPI200_NIGHT] Failed to read {night_path}: {e}")

    if not history and existing_item and "history" in existing_item:
        history = list(existing_item["history"])

    # 2. Fast-path: 야간장 마감 구간(06:02~18:00 / 주말)에 중앙 DB에 최신 확정 종가가 있으면 외부 호출 0건으로 즉시 반환
    if not is_market_open and not force and db_latest and db_latest.get("is_final") == 1:
        expected_closed = _get_expected_closed_night_date(now_kst)
        if db_latest["trade_date"] >= expected_closed:
            p = round(float(db_latest["close"]), 2)
            o = round(float(db_latest["open"] if db_latest.get("open") is not None else p), 2)
            h = round(float(db_latest["high"] if db_latest.get("high") is not None else p), 2)
            l = round(float(db_latest["low"] if db_latest.get("low") is not None else p), 2)
            chg = round(float(db_latest.get("change_amt") or 0.0), 2)
            pct = round(float(db_latest.get("change_pct") or 0.0), 2)
            if chg == 0.0 and pct == 0.0 and len(history) >= 2:
                prev_p = history[-2]["value"]
                chg = round(p - prev_p, 2)
                pct = round((chg / prev_p) * 100, 2) if prev_p else 0.0
            print(f"[KOSPI200_NIGHT] Served finalized close from Central DB ({db_latest['trade_date']}: {p}, {chg:+.2f}, {pct:+.2f}%)")
            return {
                "ticker": "KOSPI200_NIGHT",
                "name": meta.get("name", "KOSPI200 야간 선물 지수"),
                "price": p,
                "change_amt": chg,
                "change_percent": pct,
                "open": o,
                "high": h,
                "low": l,
                "close": p,
                "history": history,
                "negative_favorable": meta.get("negative_favorable", False),
                "is_integer_only": False,
                "is_percent": False,
                "trade_date": db_latest["trade_date"],
                "source": "CENTRAL_DB"
            }

    # 3. Live fetch (야간장 개장 중이거나 DB 미갱신/강제새로고침 시)
    live_data = None

    # Step A: PreKOSPI KRX Night Session Feed
    try:
        live_data = fetch_prekospi_night_session()
        if live_data:
            print(f"[KOSPI200_NIGHT] Fetched from KRX Night Session Feed: {live_data['price']} ({live_data['change_amt']:+.2f}, {live_data['change_percent']:+.2f}%) [isOpen={live_data.get('is_open')}]")
    except Exception as e:
        print(f"[KOSPI200_NIGHT] Error querying night feed: {e}")

    # Step B: Fallback to KIS Developers API
    if not live_data:
        try:
            kis_quote = fetch_kis_future_quote()
            if kis_quote:
                t_date = _get_expected_closed_night_date(now_kst) if not is_market_open else (
                    now_kst.strftime("%Y-%m-%d") if now_kst.hour < 18 else (now_kst + timedelta(days=1)).strftime("%Y-%m-%d")
                )
                live_data = {
                    "price": kis_quote["price"],
                    "open": kis_quote["open"],
                    "high": kis_quote["high"],
                    "low": kis_quote["low"],
                    "close": kis_quote["close"],
                    "change_amt": kis_quote["change"],
                    "change_percent": kis_quote["change_pct"],
                    "trade_date": t_date,
                    "is_open": is_market_open,
                    "source": "KIS"
                }
                print(f"[KOSPI200_NIGHT] Fetched from KIS Developers API: {live_data['price']} ({live_data['change_amt']:+.2f}, {live_data['change_percent']:+.2f}%)")
        except Exception as e:
            print(f"[KOSPI200_NIGHT] Error querying KIS API: {e}")

    if live_data:
        p = round(float(live_data["price"]), 2)
        o = round(float(live_data.get("open", p)), 2)
        h = round(float(live_data.get("high", p)), 2)
        l = round(float(live_data.get("low", p)), 2)
        c = round(float(live_data.get("close", p)), 2)
        chg = round(float(live_data.get("change_amt", 0.0)), 2)
        pct = round(float(live_data.get("change_percent", 0.0)), 2)
        t_date = live_data.get("trade_date", now_kst.strftime("%Y-%m-%d"))
        session_is_open = bool(live_data.get("is_open", is_market_open))

        # 세션 마감 확정 상태(isOpen=False)일 때만 중앙 DB에 확정 종가(is_final=1) 저장 (장중 임시가는 과거 이력 오염 방지)
        if not session_is_open:
            _save_night_futures_to_db(live_data, is_final=1)

        # 표시용 차트 히스토리 결합 (확정 이력 + 현재 세션 1건)
        display_history = list(history)
        if display_history:
            last_hist_date = display_history[-1]["date"]
            if t_date > last_hist_date:
                display_history.append({"date": t_date, "value": p})
            elif t_date == last_hist_date:
                display_history[-1] = {"date": t_date, "value": p}
        else:
            display_history.append({"date": t_date, "value": p})
        display_history = display_history[-200:]

        # Sync to krx_cache.json
        try:
            hist_iso = [{"date": f"{item['date']}T00:00:00.000Z", "value": item["value"]} for item in display_history]
            update_krx_cache_json({
                "kospi200_night": {
                    "price": p,
                    "changeAmt": chg,
                    "changePercent": pct,
                    "open": o,
                    "high": h,
                    "low": l,
                    "close": c,
                    "history": hist_iso
                }
            })
        except Exception as e:
            print(f"[KOSPI200_NIGHT] Failed to sync krx_cache.json: {e}")

        return {
            "ticker": "KOSPI200_NIGHT",
            "name": meta.get("name", "KOSPI200 야간 선물 지수"),
            "price": p,
            "change_amt": chg,
            "change_percent": pct,
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "history": display_history,
            "negative_favorable": meta.get("negative_favorable", False),
            "is_integer_only": False,
            "is_percent": False,
            "trade_date": t_date,
            "source": live_data.get("source")
        }

    # Step C: Fallback to confirmed DB/file history
    if db_latest:
        p = round(float(db_latest["close"]), 2)
        o = round(float(db_latest["open"] if db_latest.get("open") is not None else p), 2)
        h = round(float(db_latest["high"] if db_latest.get("high") is not None else p), 2)
        l = round(float(db_latest["low"] if db_latest.get("low") is not None else p), 2)
        chg = round(float(db_latest.get("change_amt") or 0.0), 2)
        pct = round(float(db_latest.get("change_pct") or 0.0), 2)
        return {
            "ticker": "KOSPI200_NIGHT",
            "name": meta.get("name", "KOSPI200 야간 선물 지수"),
            "price": p,
            "change_amt": chg,
            "change_percent": pct,
            "open": o,
            "high": h,
            "low": l,
            "close": p,
            "history": history,
            "negative_favorable": meta.get("negative_favorable", False),
            "is_integer_only": False,
            "is_percent": False,
            "trade_date": db_latest["trade_date"],
            "source": "CENTRAL_DB_FALLBACK"
        }

    if history:
        latest_p = history[-1]["value"]
        prev_p = history[-2]["value"] if len(history) >= 2 else latest_p
        chg = round(latest_p - prev_p, 2)
        pct = round((chg / prev_p) * 100, 2) if prev_p else 0.0
        return {
            "ticker": "KOSPI200_NIGHT",
            "name": meta.get("name", "KOSPI200 야간 선물 지수"),
            "price": latest_p,
            "change_amt": chg,
            "change_percent": pct,
            "open": latest_p,
            "high": latest_p,
            "low": latest_p,
            "close": latest_p,
            "history": history,
            "negative_favorable": meta.get("negative_favorable", False),
            "is_integer_only": False,
            "is_percent": False,
            "trade_date": history[-1]["date"],
            "source": "HISTORY_CACHE"
        }

    return existing_item



def is_valid_num(val):
    if val is None:
        return False
    try:
        f = float(val)
        return not (math.isnan(f) or math.isinf(f))
    except (ValueError, TypeError):
        return False

def fetch_naver_overseas_history(ticker, max_pages=3):
    """
    Fetch overseas stock price history from Naver Mobile/PC API.
    Used as an enrichment fallback when Yahoo Finance daily history is truncated or missing
    (e.g. corporate actions, stock splits like SNDK, or API outages).
    Supports NASDAQ (.O), NYSE (.N), AMEX (.A), and bare ticker.
    """
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    suffixes = [".O", ".N", ".A", ""]
    items = []
    found_code = None
    for suf in suffixes:
        code = f"{ticker}{suf}"
        try:
            url = f"https://api.stock.naver.com/stock/{code}/price?pageSize=60&page=1"
            r = requests.get(url, headers=headers, timeout=4)
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, list) and len(data) > 0 and "closePrice" in data[0]:
                    items.extend(data)
                    found_code = code
                    break
        except Exception:
            continue

    if not found_code:
        return []

    for p in range(2, max_pages + 1):
        try:
            url = f"https://api.stock.naver.com/stock/{found_code}/price?pageSize=60&page={p}"
            r = requests.get(url, headers=headers, timeout=4)
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, list) and len(data) > 0:
                    items.extend(data)
                else:
                    break
            else:
                break
        except Exception:
            break

    history = []
    for x in reversed(items):
        try:
            d = x["localTradedAt"][:10]
            val = round(float(x["closePrice"].replace(",", "")), 4)
            history.append({"date": d, "value": val})
        except Exception:
            pass
    return history

def fetch_yahoo_bulk(tickers):
    """
    Fetch real-time quotes and daily OHLCV history for multiple tickers via yfinance.
    Uses ThreadPoolExecutor to fetch real-time fast_info and history_metadata in parallel,
    ensuring that the latest trading session (e.g. Friday close or live session) is never
    dropped even if Yahoo Finance's daily candle table has null/NaN in Close.
    """
    results = {}
    if not tickers:
        return results

    # 1. Fetch live quotes and session metadata in parallel (fast, ~2 seconds for 30 tickers)
    def fetch_live_info(sym):
        try:
            t = yf.Ticker(sym)
            meta = t.get_history_metadata() or {}
            fi = t.fast_info
            
            # Prioritize official regularMarketPrice from meta, then fast_info lastPrice
            lp = meta.get("regularMarketPrice")
            if not is_valid_num(lp):
                lp = fi.get("lastPrice")
            if not is_valid_num(lp):
                lp = None

            # Official Previous Close:
            # 1. meta previousClose
            # 2. fast_info regularMarketPreviousClose (for equities/ETFs/indices)
            # 3. fast_info previousClose (for crypto, forex, commodities where regularMarketPreviousClose is NaN)
            pc = meta.get("previousClose")
            if not is_valid_num(pc):
                pc = fi.get("regularMarketPreviousClose")
            if not is_valid_num(pc):
                pc = fi.get("previousClose")
            if not is_valid_num(pc):
                pc = None

            ypct = meta.get("regularMarketChangePercent")
            if not is_valid_num(ypct):
                ypct = None

            op = fi.get("open")
            if not is_valid_num(op):
                op = None
            hi = meta.get("regularMarketDayHigh") or fi.get("dayHigh")
            if not is_valid_num(hi):
                hi = None
            lo = meta.get("regularMarketDayLow") or fi.get("dayLow")
            if not is_valid_num(lo):
                lo = None
            tz_name = fi.timezone or meta.get("exchangeTimezoneName") or "America/New_York"

            rmt = meta.get("regularMarketTime")
            t_date = None
            if rmt:
                try:
                    t_date = datetime.fromtimestamp(rmt, pytz.timezone(tz_name)).strftime("%Y-%m-%d")
                except Exception:
                    pass
            return sym, {
                "price": lp,
                "prev_close": pc,
                "yahoo_pct": ypct,
                "open": op,
                "high": hi,
                "low": lo,
                "trade_date": t_date,
                "tz_name": tz_name
            }
        except Exception:
            return sym, None

    max_workers = min(16, len(tickers))
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        live_infos = dict(ex.map(fetch_live_info, tickers))

    # 2. Bulk download 1-year historical daily candles
    try:
        df = yf.download(tickers, period="1y", interval="1d", group_by="ticker", progress=False, threads=True)
    except Exception as e:
        print(f"Error in yf.download: {e}")
        df = pd.DataFrame()

    is_multi = isinstance(df.columns, pd.MultiIndex)

    for ticker in tickers:
        try:
            live = live_infos.get(ticker)
            tdf = pd.DataFrame()
            candle_last_date = None
            if not df.empty:
                if is_multi:
                    if ticker in df.columns.levels[0]:
                        raw_tdf = df[ticker]
                        if not raw_tdf.empty:
                            candle_last_date = raw_tdf.index[-1].strftime("%Y-%m-%d")
                        tdf = raw_tdf.dropna(subset=["Close"])
                else:
                    if not df.empty:
                        candle_last_date = df.index[-1].strftime("%Y-%m-%d")
                    tdf = df.dropna(subset=["Close"])

            history = []
            if not tdf.empty:
                history = [
                    {"date": idx.strftime("%Y-%m-%d"), "value": round(float(row["Close"]), 4)}
                    for idx, row in tdf.iterrows()
                    if is_valid_num(row.get("Close"))
                ]

            # Yahoo Finance의 히스토리가 비정상적으로 누락/단절된 경우 (예: SNDK 주식분할 등의 이슈로 30개 미만)
            # 네이버 해외주식 시세 API에서 과거 시세를 조회하여 보강
            if len(history) < 30 and not ticker.startswith("^") and not ticker.endswith(".KS") and not ticker.endswith(".KQ"):
                naver_hist = fetch_naver_overseas_history(ticker, max_pages=3)
                if len(naver_hist) > len(history):
                    naver_date_set = {h["date"] for h in naver_hist}
                    merged = list(naver_hist)
                    for h in history:
                        if h["date"] not in naver_date_set:
                            merged.append(h)
                    merged.sort(key=lambda x: x["date"])
                    history = merged

            price = None
            prev_close = None
            open_val = None
            high_val = None
            low_val = None

            last_hist_date = history[-1]["date"] if history else None

            tz_name = (live.get("tz_name") if live else None) or ("Asia/Tokyo" if ticker.endswith(".T") else "America/New_York")
            try:
                today_exchange = datetime.now(pytz.timezone(tz_name)).strftime("%Y-%m-%d")
            except Exception:
                today_exchange = datetime.now().strftime("%Y-%m-%d")

            live_date = live.get("trade_date") if live else None
            effective_date = live_date or candle_last_date or today_exchange

            # Integrate live session info if available
            if live and is_valid_num(live.get("price")):
                live_price = float(live["price"])
                live_prev = float(live["prev_close"]) if is_valid_num(live.get("prev_close")) else None

                hist_fallback_prev = None
                if len(history) >= 2 and is_valid_num(history[-2].get("value")):
                    hist_fallback_prev = float(history[-2]["value"])
                elif history and is_valid_num(history[-1].get("value")):
                    hist_fallback_prev = float(history[-1]["value"])

                price = live_price
                prev_close = live_prev if live_prev is not None else hist_fallback_prev
                open_val = float(live["open"]) if is_valid_num(live.get("open")) else price
                high_val = float(live["high"]) if is_valid_num(live.get("high")) else max(live_price, open_val)
                low_val = float(live["low"]) if is_valid_num(live.get("low")) else min(live_price, open_val)

                if history:
                    if effective_date > last_hist_date:
                        history.append({"date": effective_date, "value": round(live_price, 4)})
                    elif effective_date == last_hist_date:
                        history[-1]["value"] = round(live_price, 4)
                    else:
                        history[-1]["value"] = round(live_price, 4)
                else:
                    history = [{"date": effective_date, "value": round(live_price, 4)}]

            # Fallback to historical daily candle if live price is not available
            if (not is_valid_num(price)) and len(tdf) >= 2:
                latest_row = tdf.iloc[-1]
                prev_row = tdf.iloc[-2]
                if is_valid_num(latest_row["Close"]):
                    price = float(latest_row["Close"])
                    prev_close = float(prev_row["Close"]) if is_valid_num(prev_row["Close"]) else None
                    open_val = float(latest_row["Open"]) if "Open" in latest_row and is_valid_num(latest_row["Open"]) else price
                    high_val = float(latest_row["High"]) if "High" in latest_row and is_valid_num(latest_row["High"]) else price
                    low_val = float(latest_row["Low"]) if "Low" in latest_row and is_valid_num(latest_row["Low"]) else price

            # Fallback to enriched history if price is still missing
            if (not is_valid_num(price)) and history:
                price = float(history[-1]["value"])
                prev_close = float(history[-2]["value"]) if len(history) >= 2 else price
                open_val = open_val or price
                high_val = high_val or price
                low_val = low_val or price

            if not is_valid_num(price):
                continue

            if is_valid_num(prev_close) and prev_close != 0:
                change_amt = round(price - prev_close, 2)
                if live and is_valid_num(live.get("yahoo_pct")):
                    change_pct = round(float(live["yahoo_pct"]), 2)
                else:
                    change_pct = round((change_amt / prev_close) * 100, 2)
            else:
                change_amt = 0.0
                change_pct = 0.0

            final_trade_date = effective_date or (history[-1]["date"] if history else None)

            meta = INDICATORS_META.get(ticker, {})
            results[ticker] = {
                "ticker": ticker,
                "name": meta.get("name", ticker),
                "price": price,
                "change_amt": change_amt,
                "change_percent": change_pct,
                "open": open_val,
                "high": high_val,
                "low": low_val,
                "close": price,
                "history": history[-200:],
                "negative_favorable": meta.get("negative_favorable", False),
                "is_integer_only": ticker in INTEGER_ONLY_TICKERS,
                "is_percent": meta.get("is_percent", False),
                "trade_date": final_trade_date
            }
        except Exception as item_err:
            print(f"Error parsing Yahoo data for {ticker}: {item_err}")

    return results

def fetch_all_market_data(force_refresh=False, wait_for_krx=False):
    """Fetch and aggregate all indicators across US, K-Market, and Semiconductor tabs."""
    all_data = {}

    # 1. Base data from local KRX Cache
    krx_data = get_krx_cache_data(force_update=False, wait=False)
    all_data.update(krx_data)

    # 2. CNN Fear & Greed
    fg_data = get_fear_and_greed()
    if fg_data:
        all_data["FEAR_GREED"] = fg_data

    # 3. Korean Market parallel direct updates
    korean_tickers = [
        "005930.KS", "009150.KS", "402340.KS", "000660.KS",
        "^KS11", "^KQ11"
    ]
    with ThreadPoolExecutor(max_workers=8) as executor:
        fut_naver = executor.map(fetch_naver_price, korean_tickers)
        fut_futures = executor.submit(fetch_kospi200_futures_direct, all_data.get("KOSPI200_FUTURES"), force_refresh)
        fut_vkospi = executor.submit(fetch_vkospi_direct, all_data.get("VKOSPI"), force_refresh)
        fut_kofia = executor.submit(
            fetch_kofia_stats_direct,
            all_data.get("CUSTOMER_DEPOSITS"),
            all_data.get("CREDIT_BALANCE"),
            all_data.get("MARGIN_CALL"),
            force_refresh
        )
        fut_fund = executor.submit(
            fetch_fundamentals_direct,
            all_data.get("KOSPI_PER"),
            all_data.get("KOSPI_PBR"),
            force_refresh
        )

        naver_results = list(fut_naver)
        try:
            reg_fut_item = fut_futures.result(timeout=15.0)
        except Exception as e:
            print(f"Error fetching KOSPI200 Futures: {e}")
            reg_fut_item = None

        try:
            vk_item = fut_vkospi.result(timeout=25.0)
        except Exception as e:
            print(f"Error fetching VKOSPI: {e}")
            vk_item = all_data.get("VKOSPI")

        try:
            kofia_items = fut_kofia.result(timeout=25.0)
        except Exception as e:
            print(f"Error fetching KOFIA: {e}")
            kofia_items = {}

        try:
            fund_items = fut_fund.result(timeout=25.0)
        except Exception as e:
            print(f"Error fetching Fundamentals: {e}")
            fund_items = {}

    for item in naver_results:
        if item:
            all_data[item["ticker"]] = item

    if reg_fut_item:
        all_data["KOSPI200_FUTURES"] = reg_fut_item

    if vk_item:
        all_data["VKOSPI"] = vk_item

    if kofia_items:
        all_data.update(kofia_items)

    if fund_items:
        all_data.update(fund_items)

    # 3b. Compute KOSPI RSI dynamically from live KOSPI (^KS11) daily close history
    ks11_item = all_data.get("^KS11")
    if ks11_item:
        rsi_item = compute_kospi_rsi(ks11_item)
        if rsi_item:
            all_data["KOSPI_RSI"] = rsi_item

    # 3c. Fetch KOSPI Trade Value dynamically (Daum -> Naver -> KRX)
    tv_item = fetch_kospi_trade_value(all_data.get("KOSPI_TRADE_VALUE"))
    if tv_item:
        all_data["KOSPI_TRADE_VALUE"] = tv_item

    # 3d. Compute KOSPI ADR dynamically from local history & Naver integration
    adr_item = compute_kospi_adr(all_data.get("ADR_INFO"))
    if adr_item:
        all_data["ADR_INFO"] = adr_item

    # 3e. Fetch KOSPI200 Night Futures dynamically from eSignal API
    night_item = fetch_kospi200_night_direct(
        existing_item=all_data.get("KOSPI200_NIGHT"),
        futures_item=all_data.get("KOSPI200_FUTURES"),
        force=force_refresh
    )
    if night_item:
        all_data["KOSPI200_NIGHT"] = night_item

    # 4. Determine remaining tickers to query from Yahoo Finance
    # 한국 종목 및 지수는 yfinance 왜곡(팬텀 스플릿, 호가 딜레이) 방지를 위해 Yahoo Finance 조회에서 영구 배제
    korean_excluded = {
        "005930.KS", "009150.KS", "402340.KS", "000660.KS",
        "^KS11", "^KQ11", "KOSPI200_FUTURES"
    }
    all_meta_tickers = list(INDICATORS_META.keys())
    excluded = set(all_data.keys()) | {"FEAR_GREED"} | korean_excluded
    yahoo_tickers = [t for t in all_meta_tickers if t not in excluded]

    # Fetch Yahoo data in bulk
    yahoo_data = fetch_yahoo_bulk(yahoo_tickers)
    all_data.update(yahoo_data)

    return all_data
