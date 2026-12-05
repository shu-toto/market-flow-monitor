#!/usr/bin/env python3
"""
世界マネーフロー・モニター データ取得＆スコア計算スクリプト
- MCS-Macro v2 / MCS-Currency 準拠（ATR正規化・対数リターン・確定足固定）
- Yahoo Finance (yfinance) から先物・暗号資産・FX計18銘柄を取得
- 出力:
    data/latest.json       : ダッシュボード表示＆外部連携用JSON
    data/history_1h.csv    : 1時間足 検証用履歴ログ（自動追記・重複排除）
    data/history_4h.csv    : 4時間足 検証用履歴ログ（自動追記・重複排除）
    data/history_1d.csv    : 日足 検証用履歴ログ（自動追記・重複排除）

使い方:
    python scripts/fetch_market_flow.py          # 実データ取得（通常実行）
    python scripts/fetch_market_flow.py --mock   # オフライン動作確認用モック実行
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

# ─────────────────────────────────────────
# 定数・パラメータ（MCS-Macro v2 準拠）
# ─────────────────────────────────────────
JST = timezone(timedelta(hours=9))
ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
LATEST_JSON_PATH = DATA_DIR / "latest.json"

K_LEN = 20          # 対数リターン期間 k
ATR_LEN = 14        # Wilder ATR期間
SM_LEN = 3          # X 平滑化 EMA期間
K_VEL = 5           # 速度 V 差分期間
VEL_SM_LEN = 3      # V 平滑化 EMA期間
K_ACC = 3           # 加速度 A 差分期間
Z_CLIP = 4.0        # 異常値クリップ上限
TRAIL_LEN = 8       # マップ上の軌跡本数
EPS = 1e-6

# マクロ9銘柄（主ティッカー＋代替ティッカー）
DXY_TICKER = "DX-Y.NYB"
MACRO_ASSETS = [
    {"key": "ES",  "name": "S&P500",    "group": "offense", "primary": "ES=F",    "fallback": "^GSPC", "fallback_1d_only": True},
    {"key": "NQ",  "name": "NASDAQ",    "group": "offense", "primary": "NQ=F",    "fallback": "^IXIC", "fallback_1d_only": True},
    {"key": "BTC", "name": "BTC",       "group": "offense", "primary": "BTC-USD", "fallback": None,    "fallback_1d_only": False},
    {"key": "ZN",  "name": "米10年債",   "group": "defense", "primary": "ZN=F",    "fallback": "IEF",   "fallback_1d_only": False},
    {"key": "ZT",  "name": "米2年債",    "group": "defense", "primary": "ZT=F",    "fallback": "SHY",   "fallback_1d_only": False},
    {"key": "GC",  "name": "金 (Gold)",  "group": "defense", "primary": "GC=F",    "fallback": "GLD",   "fallback_1d_only": False},
    {"key": "CL",  "name": "原油 (WTI)", "group": "infl",    "primary": "CL=F",    "fallback": "BZ=F",  "fallback_1d_only": False},
    {"key": "HG",  "name": "銅 (Copper)","group": "offense", "primary": "HG=F",    "fallback": "CPER",  "fallback_1d_only": False},
    {"key": "DX",  "name": "ドル指数",   "group": "cash",    "primary": DXY_TICKER, "fallback": None,    "fallback_1d_only": False},
]

# FX USDハブ8ペア（MCS-Currency 同一構成）
FX_PAIRS = {
    "EUR": ("EURUSD=X", False),
    "GBP": ("GBPUSD=X", False),
    "AUD": ("AUDUSD=X", False),
    "NZD": ("NZDUSD=X", False),
    "JPY": ("USDJPY=X", True),
    "CAD": ("USDCAD=X", True),
    "MXN": ("USDMXN=X", True),
    "CHF": ("USDCHF=X", True),
}
CCY_LIST = ["USD", "JPY", "EUR", "GBP", "AUD", "NZD", "CAD", "MXN", "CHF"]

# 合成DXYウェイト（ICE DXY法定比率からSEKを除き正規化）
# USD高方向がプラス: EUR(-), GBP(-), JPY(+), CAD(+), CHF(+)
SYNTH_DXY_WEIGHTS = {
    "EUR": -0.576,
    "JPY":  0.136,
    "GBP": -0.119,
    "CAD":  0.091,
    "CHF":  0.036,
}


# ─────────────────────────────────────────
# ユーティリティ
# ─────────────────────────────────────────
def safe_round(val: Any, digits: int = 3) -> Optional[float]:
    if val is None or (isinstance(val, float) and (math.isnan(val) or math.isinf(val))):
        return None
    return round(float(val), digits)


def fmt_jst(dt: pd.Timestamp) -> str:
    if dt.tzinfo is None:
        dt = dt.tz_localize("UTC")
    return dt.tz_convert(JST).isoformat(timespec="minutes")


def fmt_utc(dt: pd.Timestamp) -> str:
    if dt.tzinfo is None:
        dt = dt.tz_localize("UTC")
    return dt.tz_convert("UTC").isoformat(timespec="minutes")


def w_avg(values: List[Optional[float]], weights: List[float]) -> Optional[float]:
    sv = 0.0
    sw = 0.0
    for v, w in zip(values, weights):
        if v is not None and not (isinstance(v, float) and math.isnan(v)):
            sv += v * w
            sw += abs(w)
    return (sv / sw) if sw > 0 else None


def clip_val(v: Optional[float], lo: float = -3.0, hi: float = 3.0) -> Optional[float]:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return None
    return max(lo, min(hi, float(v)))


# ─────────────────────────────────────────
# MCS準拠 ATR正規化・対数リターン計算
# ─────────────────────────────────────────
def compute_mcs_series(df: pd.DataFrame, invert: bool = False) -> pd.DataFrame:
    """
    取引があったバーのみ（NaN除去済みOHLC）を受け取り、
    MCS-Macro v2 と同一の X, V, A, rollover_jump を計算して返す。
    """
    if df is None or df.empty:
        return pd.DataFrame(columns=["close", "x", "v", "a", "rollover_jump"])

    d = df[["Open", "High", "Low", "Close"]].dropna().copy()
    d = d[d["Close"] > 0]
    if len(d) < K_LEN + ATR_LEN + 5:
        return pd.DataFrame(columns=["close", "x", "v", "a", "rollover_jump"])

    close = d["Close"].astype(float)
    high = d["High"].astype(float)
    low = d["Low"].astype(float)
    prev_close = close.shift(1)

    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)

    # Wilder RMA (Pine ta.atr と同一)
    atr = tr.ewm(alpha=1.0 / ATR_LEN, adjust=False, min_periods=ATR_LEN).mean()

    lr = np.log(close / close.shift(K_LEN))
    if invert:
        lr = -lr

    sig = np.log((close + atr) / close)
    den = np.maximum(sig * math.sqrt(K_LEN), EPS)
    un = (lr / den).clip(-Z_CLIP, Z_CLIP)

    x = un.ewm(span=SM_LEN, adjust=False).mean()
    v = (x - x.shift(K_VEL)).ewm(span=VEL_SM_LEN, adjust=False).mean()
    a = v - v.shift(K_ACC)

    # 限月交代・データ異常の単発飛び検知（1バー変化が 8*sigma 超）
    lr1 = np.log(close / prev_close).abs()
    rollover_jump = (lr1 > (8.0 * np.maximum(sig, EPS))).fillna(False)

    out = pd.DataFrame(
        {
            "close": close,
            "x": x,
            "v": v,
            "a": a,
            "rollover_jump": rollover_jump,
        },
        index=d.index,
    )
    return out.dropna(subset=["x"])


def drop_unconfirmed_last_bar(df: pd.DataFrame, tf: str, now_utc: pd.Timestamp) -> pd.DataFrame:
    """
    未確定の最新バーを除外し、直前に確定した足までを返す（1本前確定ルール）。
    """
    if df is None or df.empty:
        return df

    idx = df.index
    if idx.tz is None:
        df = df.copy()
        df.index = idx.tz_localize("UTC")
    else:
        df = df.copy()
        df.index = idx.tz_convert("UTC")

    if tf == "1h":
        cutoff = now_utc.floor("1h")
        return df[df.index < cutoff]
    elif tf == "4h":
        cutoff = now_utc.floor("4h")
        return df[df.index < cutoff]
    elif tf == "1d":
        # 当日UTC日付のバーは未確定とみなして除外
        cutoff = now_utc.floor("1D")
        res = df[df.index < cutoff]
        return res if not res.empty else df.iloc[:-1]
    return df


def resample_1h_to_4h(df_1h: pd.DataFrame) -> pd.DataFrame:
    if df_1h is None or df_1h.empty:
        return pd.DataFrame(columns=["Open", "High", "Low", "Close"])
    d = df_1h.copy()
    if d.index.tz is None:
        d.index = d.index.tz_localize("UTC")
    else:
        d.index = d.index.tz_convert("UTC")
    agg = d.resample("4h", label="left", closed="left").agg(
        {"Open": "first", "High": "max", "Low": "min", "Close": "last"}
    )
    return agg.dropna()


def is_series_stale(calc_df: pd.DataFrame, tf: str, ref_time_utc: pd.Timestamp) -> bool:
    if calc_df is None or calc_df.empty:
        return True
    last_ts = calc_df.index[-1]
    if last_ts.tzinfo is None:
        last_ts = last_ts.tz_localize("UTC")
    else:
        last_ts = last_ts.tz_convert("UTC")

    age_hours = (ref_time_utc - last_ts).total_seconds() / 3600.0
    if tf == "1h":
        max_age, flat_n = 6.0, 5
    elif tf == "4h":
        max_age, flat_n = 16.0, 3
    else:
        max_age, flat_n = 120.0, 3  # 5日（連休考慮）

    if age_hours > max_age:
        return True

    if len(calc_df) >= flat_n:
        recent_closes = calc_df["close"].iloc[-flat_n:]
        if recent_closes.nunique() <= 1:
            return True
    return False


# ─────────────────────────────────────────
# データ取得（yfinance / モック）
# ─────────────────────────────────────────
def _normalize_yf_df(raw: pd.DataFrame, ticker: str) -> pd.DataFrame:
    if raw is None or raw.empty:
        return pd.DataFrame()
    if isinstance(raw.columns, pd.MultiIndex):
        # yfinance >= 0.2.50 の MultiIndex 対応
        if ticker in raw.columns.get_level_values(0):
            df = raw[ticker].copy()
        elif ticker in raw.columns.get_level_values(-1):
            df = raw.xs(ticker, axis=1, level=-1).copy()
        else:
            return pd.DataFrame()
    else:
        df = raw.copy()

    needed = ["Open", "High", "Low", "Close"]
    if not all(c in df.columns for c in needed):
        return pd.DataFrame()
    df = df[needed].dropna()
    if df.empty:
        return pd.DataFrame()
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    else:
        df.index = df.index.tz_convert("UTC")
    return df.sort_index()


def fetch_yfinance_data() -> Tuple[Dict[str, pd.DataFrame], Dict[str, pd.DataFrame], Optional[float]]:
    import yfinance as yf

    all_tickers = set()
    for a in MACRO_ASSETS:
        all_tickers.add(a["primary"])
        if a["fallback"]:
            all_tickers.add(a["fallback"])
    for sym, _ in FX_PAIRS.values():
        all_tickers.add(sym)
    all_tickers.add("^VIX")

    ticker_list = sorted(all_tickers)
    print(f"[INFO] Downloading 1h data for {len(ticker_list)} tickers...")
    raw_1h = yf.download(
        tickers=ticker_list,
        period="60d",
        interval="1h",
        group_by="ticker",
        auto_adjust=False,
        progress=False,
        threads=True,
    )

    print(f"[INFO] Downloading 1d data for {len(ticker_list)} tickers...")
    raw_1d = yf.download(
        tickers=ticker_list,
        period="6mo",
        interval="1d",
        group_by="ticker",
        auto_adjust=False,
        progress=False,
        threads=True,
    )

    data_1h: Dict[str, pd.DataFrame] = {}
    data_1d: Dict[str, pd.DataFrame] = {}

    for t in ticker_list:
        df1h = _normalize_yf_df(raw_1h, t)
        df1d = _normalize_yf_df(raw_1d, t)
        if not df1h.empty:
            data_1h[t] = df1h
        if not df1d.empty:
            data_1d[t] = df1d

    # VIX 最新値
    vix_val = None
    for src in (data_1h.get("^VIX"), data_1d.get("^VIX")):
        if src is not None and not src.empty:
            vix_val = float(src["Close"].iloc[-1])
            break

    return data_1h, data_1d, vix_val


def generate_mock_data(now_utc: pd.Timestamp) -> Tuple[Dict[str, pd.DataFrame], Dict[str, pd.DataFrame], float]:
    """オフライン検証用：リアルなボラティリティとトレンドを持つ18銘柄のダミーOHLCを生成"""
    rng = np.random.default_rng(20261204)
    idx_1h = pd.date_range(end=now_utc.floor("1h"), periods=60 * 24, freq="1h", tz="UTC")
    idx_1d = pd.date_range(end=now_utc.floor("1D"), periods=130, freq="1D", tz="UTC")

    # シナリオ：王道リスクオン（株・BTC・銅が上昇、債券売り、ドルやや強・円安）
    specs = {
        "ES=F":     (6000.0,  0.00025, 0.0030),
        "NQ=F":     (21000.0, 0.00032, 0.0040),
        "BTC-USD":  (96000.0, 0.00055, 0.0085),
        "ZN=F":     (110.0,  -0.00018, 0.0018),
        "ZT=F":     (103.0,  -0.00010, 0.0008),
        "GC=F":     (2680.0, -0.00005, 0.0028),
        "CL=F":     (71.0,    0.00012, 0.0055),
        "HG=F":     (4.25,    0.00022, 0.0042),
        DXY_TICKER: (106.0,   0.00015, 0.0018),
        "EURUSD=X": (1.055,  -0.00012, 0.0018),
        "GBPUSD=X": (1.270,  -0.00005, 0.0020),
        "AUDUSD=X": (0.655,   0.00018, 0.0024),
        "NZDUSD=X": (0.592,   0.00014, 0.0025),
        "USDJPY=X": (153.5,   0.00028, 0.0025),
        "USDCAD=X": (1.400,   0.00008, 0.0016),
        "USDMXN=X": (20.20,  -0.00004, 0.0032),
        "USDCHF=X": (0.885,   0.00016, 0.0020),
    }

    def make_ohlc(idx: pd.DatetimeIndex, start_px: float, drift: float, vol: float) -> pd.DataFrame:
        n = len(idx)
        # 終盤にかけて流れが出るようにわずかにドリフトを強める
        t_curve = np.linspace(0.3, 1.8, n)
        rets = drift * t_curve + rng.normal(0, vol, n)
        close = start_px * np.exp(np.cumsum(rets))
        open_p = np.roll(close, 1)
        open_p[0] = start_px
        spread = np.abs(rng.normal(0, vol * 0.6, n))
        high = np.maximum(open_p, close) * (1.0 + spread)
        low = np.minimum(open_p, close) * (1.0 - spread)
        return pd.DataFrame({"Open": open_p, "High": high, "Low": low, "Close": close}, index=idx)

    data_1h: Dict[str, pd.DataFrame] = {}
    data_1d: Dict[str, pd.DataFrame] = {}
    for sym, (px, dr, vl) in specs.items():
        data_1h[sym] = make_ohlc(idx_1h, px, dr, vl)
        data_1d[sym] = make_ohlc(idx_1d, px, dr * 4.5, vl * 2.8)
    return data_1h, data_1d, 15.8


# ─────────────────────────────────────────
# 時間軸ごとのスコア＆4マップ計算エンジン
# ─────────────────────────────────────────
def build_timeframe_snapshot(
    tf: str,
    raw_map: Dict[str, pd.DataFrame],
    now_utc: pd.Timestamp,
) -> Dict[str, Any]:
    """
    指定時間足（'1h', '4h', '1d'）について、
    各マクロ9銘柄・為替9通貨・4枚の2軸マップ（直近TRAIL_LEN本の軌跡含む）を計算する。
    """
    # 1. FX8ペアの計算
    fx_calc: Dict[str, pd.DataFrame] = {}
    fx_stale: Dict[str, bool] = {}
    for ccy, (sym, inv) in FX_PAIRS.items():
        df_raw = raw_map.get(sym)
        if df_raw is not None and not df_raw.empty:
            df_conf = drop_unconfirmed_last_bar(df_raw, tf, now_utc)
            calc = compute_mcs_series(df_conf, invert=inv)
        else:
            calc = pd.DataFrame()
        fx_calc[ccy] = calc
        fx_stale[ccy] = is_series_stale(calc, tf, now_utc)

    # 2. マクロ9銘柄の計算（代替ティッカー＆合成DXYフォールバック付き）
    macro_calc: Dict[str, pd.DataFrame] = {}
    macro_stale: Dict[str, bool] = {}
    macro_source: Dict[str, str] = {}
    rollover_jumps: List[str] = []

    for asset in MACRO_ASSETS:
        key = asset["key"]
        pri = asset["primary"]
        fb = asset["fallback"]

        chosen_calc = pd.DataFrame()
        chosen_src = pri

        # 主ティッカー試行
        df_pri = raw_map.get(pri)
        if df_pri is not None and not df_pri.empty:
            df_conf = drop_unconfirmed_last_bar(df_pri, tf, now_utc)
            c_pri = compute_mcs_series(df_conf, invert=False)
            if not c_pri.empty and not is_series_stale(c_pri, tf, now_utc):
                chosen_calc = c_pri
                chosen_src = pri
            elif not c_pri.empty:
                chosen_calc = c_pri  # 一旦保持（代替があれば上書き）

        # 主が欠損または休場なら代替ティッカー試行
        if (chosen_calc.empty or is_series_stale(chosen_calc, tf, now_utc)) and fb:
            if not (asset["fallback_1d_only"] and tf != "1d"):
                df_fb = raw_map.get(fb)
                if df_fb is not None and not df_fb.empty:
                    df_conf_fb = drop_unconfirmed_last_bar(df_fb, tf, now_utc)
                    c_fb = compute_mcs_series(df_conf_fb, invert=False)
                    if not c_fb.empty and not is_series_stale(c_fb, tf, now_utc):
                        chosen_calc = c_fb
                        chosen_src = fb

        # ドル指数が欠損・休場ならFXから合成DXYを作成
        if key == "DX" and (chosen_calc.empty or is_series_stale(chosen_calc, tf, now_utc)):
            valid_fx = [c for c in SYNTH_DXY_WEIGHTS if not fx_calc[c].empty]
            if len(valid_fx) >= 3:
                common_idx = fx_calc[valid_fx[0]].index
                for c in valid_fx[1:]:
                    common_idx = common_idx.union(fx_calc[c].index)
                common_idx = common_idx.sort_values()
                w_sum = sum(abs(SYNTH_DXY_WEIGHTS[c]) for c in valid_fx)
                sx = pd.Series(0.0, index=common_idx)
                sv = pd.Series(0.0, index=common_idx)
                for c in valid_fx:
                    w = SYNTH_DXY_WEIGHTS[c] / w_sum
                    # fx_calc[c] は「通貨cの強さ（USD比）」なので、EUR等の上昇はドル安(-)
                    # FX_PAIRSでJPY等はすでにinvert=Trueで「JPYの強さ」になっているため、
                    # 通貨cの上昇はすべてドル安方向 → 符号は一律マイナスを掛ける！
                    # (確認: EUR強→ドル安(-), JPY強→ドル安(-))
                    s_x = fx_calc[c]["x"].reindex(common_idx).ffill().fillna(0.0)
                    s_v = fx_calc[c]["v"].reindex(common_idx).ffill().fillna(0.0)
                    sx += (-abs(w)) * s_x
                    sv += (-abs(w)) * s_v
                # 合成値に終値はないため、横ばい判定には合成スコアを使う。
                chosen_calc = pd.DataFrame(
                    {"close": sx, "x": sx, "v": sv, "a": 0.0, "rollover_jump": False},
                    index=common_idx,
                )
                chosen_src = "SYNTH_DXY"

        macro_calc[key] = chosen_calc
        macro_stale[key] = is_series_stale(chosen_calc, tf, now_utc)
        macro_source[key] = chosen_src

        if not chosen_calc.empty and bool(chosen_calc["rollover_jump"].iloc[-1]):
            rollover_jumps.append(key)

    # 3. 共通タイムライン（直近 TRAIL_LEN 本）を構築
    # 基準タイムラインは稼働中の代表銘柄（BTC, ES, USDJPY等）のユニオンから直近N本
    all_timestamps = set()
    for key in ("BTC", "ES", "GC", "ZN"):
        if not macro_calc[key].empty:
            all_timestamps.update(macro_calc[key].index[-TRAIL_LEN * 2 :])
    for ccy in ("EUR", "JPY", "AUD"):
        if not fx_calc[ccy].empty:
            all_timestamps.update(fx_calc[ccy].index[-TRAIL_LEN * 2 :])

    if not all_timestamps:
        raise RuntimeError(f"No valid bars available for timeframe {tf}")

    timeline = sorted(all_timestamps)[-TRAIL_LEN:]
    latest_ts = timeline[-1]

    def get_val_at(df: pd.DataFrame, ts: pd.Timestamp, col: str, is_stale_flag: bool) -> Optional[float]:
        if df is None or df.empty:
            return None
        # ts 以前で直近の確定値を参照（未来参照なし）
        sub = df.loc[:ts]
        if sub.empty:
            return None
        # 最新時点かつ休場扱いなら合成軸から除外
        if ts == latest_ts and is_stale_flag:
            return None
        val = sub[col].iloc[-1]
        return None if pd.isna(val) else float(val)

    def get_ccy_scores_at(ts: pd.Timestamp) -> Dict[str, Optional[float]]:
        raw_s: Dict[str, Optional[float]] = {"USD": 0.0}
        valid_vals = [0.0]
        for ccy in FX_PAIRS:
            v = get_val_at(fx_calc[ccy], ts, "x", False)
            raw_s[ccy] = v
            if v is not None:
                valid_vals.append(v)
        mean_val = sum(valid_vals) / len(valid_vals) if valid_vals else 0.0
        return {c: (v - mean_val if v is not None else None) for c, v in raw_s.items()}

    # 4. 軌跡（直近TRAIL_LEN本）の4マップ座標を計算
    trails: Dict[str, List[Dict[str, Any]]] = {
        "panel1_macro": [],
        "panel2_dollar_infl": [],
        "panel3_quality": [],
        "panel4_fx": [],
    }

    for ts in timeline:
        m = {
            a["key"]: get_val_at(macro_calc[a["key"]], ts, "x", macro_stale[a["key"]])
            for a in MACRO_ASSETS
        }
        ccy_s = get_ccy_scores_at(ts)

        # Panel 1: 全体マップ（攻め vs 守り）
        p1_x = w_avg([m["ES"], m["BTC"], m["HG"]], [0.45, 0.30, 0.25])
        p1_y = w_avg([m["ZN"], m["GC"]], [0.55, 0.45])
        if p1_x is not None and p1_y is not None:
            trails["panel1_macro"].append({"t": fmt_jst(ts), "x": safe_round(p1_x), "y": safe_round(p1_y)})

        # Panel 2: ドル × インフレ資源
        p2_x = m["DX"]
        p2_y = w_avg([m["CL"], m["GC"], m["HG"]], [0.45, 0.30, 0.25])
        if p2_x is not None and p2_y is not None:
            trails["panel2_dollar_infl"].append({"t": fmt_jst(ts), "x": safe_round(p2_x), "y": safe_round(p2_y)})

        # Panel 3: 資金の質（BTC vs 株 / 金 vs 債券）
        p3_x = clip_val(0.7 * (m["BTC"] - m["ES"]), -3.0, 3.0) if (m["BTC"] is not None and m["ES"] is not None) else None
        p3_y = clip_val(0.7 * (m["GC"] - m["ZN"]), -3.0, 3.0) if (m["GC"] is not None and m["ZN"] is not None) else None
        if p3_x is not None and p3_y is not None:
            trails["panel3_quality"].append({"t": fmt_jst(ts), "x": safe_round(p3_x), "y": safe_round(p3_y)})

        # Panel 4: 為替波及（直交FXマップ）
        risk_pair = w_avg([ccy_s["AUD"], ccy_s["NZD"]], [0.5, 0.5])
        safe_pair = w_avg([ccy_s["JPY"], ccy_s["CHF"]], [0.5, 0.5])
        eur_gbp = w_avg([ccy_s["EUR"], ccy_s["GBP"]], [0.5, 0.5])
        p4_x = (risk_pair - safe_pair) if (risk_pair is not None and safe_pair is not None) else None
        p4_y = (ccy_s["USD"] - eur_gbp) if (ccy_s["USD"] is not None and eur_gbp is not None) else None
        if p4_x is not None and p4_y is not None:
            trails["panel4_fx"].append({"t": fmt_jst(ts), "x": safe_round(p4_x), "y": safe_round(p4_y)})

    # 5. 上部ランキング（最新確定足）
    ranking = []
    for a in MACRO_ASSETS:
        k = a["key"]
        df_c = macro_calc[k]
        st = macro_stale[k]
        xv = float(df_c["x"].iloc[-1]) if not df_c.empty else None
        vv = float(df_c["v"].iloc[-1]) if (not df_c.empty and pd.notna(df_c["v"].iloc[-1])) else None
        ranking.append(
            {
                "key": k,
                "name": a["name"],
                "group": a["group"],
                "source": macro_source[k],
                "x": safe_round(xv),
                "v": safe_round(vv),
                "stale": bool(st),
            }
        )
    # 稼働中を先・スコア降順で並べる
    ranking.sort(key=lambda r: (r["stale"], -(r["x"] if r["x"] is not None else -999.0)))

    # 6. 9通貨ランキング（最新確定足）
    latest_ccy = get_ccy_scores_at(latest_ts)
    ccy_ranking = [
        {"ccy": c, "s": safe_round(latest_ccy[c])}
        for c in CCY_LIST
        if latest_ccy[c] is not None
    ]
    ccy_ranking.sort(key=lambda r: -r["s"])

    return {
        "tf": tf,
        "bar_time_utc": fmt_utc(latest_ts),
        "bar_time_jst": fmt_jst(latest_ts),
        "ranking": ranking,
        "ccy_ranking": ccy_ranking,
        "maps": trails,
        "rollover_jumps": rollover_jumps,
    }


# ─────────────────────────────────────────
# レジーム判定＆警戒フラグ
# ─────────────────────────────────────────
def classify_regime(p1_pt: Optional[Dict[str, Any]]) -> Dict[str, str]:
    if not p1_pt or p1_pt["x"] is None or p1_pt["y"] is None:
        return {
            "primary_quadrant": "NEUTRAL",
            "label_ja": "データ待機中",
            "detail_ja": "十分な確定データが揃っていません。",
        }
    x, y = p1_pt["x"], p1_pt["y"]
    if abs(x) < 0.25 and abs(y) < 0.25:
        return {
            "primary_quadrant": "NEUTRAL",
            "label_ja": "中立・方向感待ち",
            "detail_ja": "攻め・守りともに大きな資金移動なし。レンジ寄り・材料待ち。",
        }
    if x >= 0 and y >= 0:
        return {
            "primary_quadrant": "Q1_LIQUIDITY",
            "label_ja": "緩和・全部買い（過剰流動性）",
            "detail_ja": "株・BTCと債券・金が同時買い。ドル安ベースのリスクオン。",
        }
    if x >= 0 and y < 0:
        return {
            "primary_quadrant": "Q4_RISK_ON",
            "label_ja": "王道リスクオン（攻め買い／債券売り）",
            "detail_ja": "景気強気・金利上昇を伴う株高。ドル円・クロス円順張りの追い風。",
        }
    if x < 0 and y >= 0:
        return {
            "primary_quadrant": "Q2_RISK_OFF",
            "label_ja": "王道リスクオフ（債券・金へ逃避）",
            "detail_ja": "リスク資産から安全資産へ退避。全面円高・クロス円ロング警戒。",
        }
    return {
        "primary_quadrant": "Q3_CASH_PANIC",
        "label_ja": "現金化パニック（株も債券も売り）",
        "detail_ja": "リスク資産・安全資産ともに売り。ドル現金回帰やトリプル安の危険帯。",
    }


def compute_5d_pct_change(df_1d: Optional[pd.DataFrame], now_utc: pd.Timestamp) -> Optional[float]:
    if df_1d is None or df_1d.empty:
        return None
    conf = drop_unconfirmed_last_bar(df_1d, "1d", now_utc)
    if len(conf) < 6:
        return None
    c_now = float(conf["Close"].iloc[-1])
    c_prev = float(conf["Close"].iloc[-6])
    if c_prev <= 0:
        return None
    return (c_now / c_prev - 1.0) * 100.0


def evaluate_warnings(
    snap_4h: Dict[str, Any],
    data_1d: Dict[str, pd.DataFrame],
    vix_val: Optional[float],
    now_utc: pd.Timestamp,
) -> List[Dict[str, Any]]:
    warnings: List[Dict[str, Any]] = []

    # 1. 現金化パニック（パネル① 4H が左下かつ X,Y ともに -0.8 以下）
    p1_list = snap_4h["maps"]["panel1_macro"]
    if p1_list:
        cur = p1_list[-1]
        if cur["x"] <= -0.8 and cur["y"] <= -0.8:
            warnings.append(
                {
                    "code": "CASH_PANIC",
                    "severity": "danger",
                    "label": "現金化パニック帯",
                    "detail": f"攻め({cur['x']:+.2f})・守り({cur['y']:+.2f})とも同時売り",
                }
            )

    # 2. DXY 5営業日急変（±2.0%超：過去EUR/USD検証の警戒ライン）
    dxy_5d = compute_5d_pct_change(data_1d.get(DXY_TICKER), now_utc)
    if dxy_5d is not None and abs(dxy_5d) >= 2.0:
        warnings.append(
            {
                "code": "DXY_SHOCK",
                "severity": "danger",
                "label": f"ドル指数 5日急変 ({dxy_5d:+.1f}%)",
                "detail": "日足DXYが5営業日で±2%超変動。EUR/USD等リピート系は警戒。",
            }
        )

    # 3. 原油 5営業日急変（±10.0%超）
    oil_5d = compute_5d_pct_change(data_1d.get("CL=F"), now_utc)
    if oil_5d is None:
        oil_5d = compute_5d_pct_change(data_1d.get("BZ=F"), now_utc)
    if oil_5d is not None and abs(oil_5d) >= 10.0:
        warnings.append(
            {
                "code": "OIL_SHOCK",
                "severity": "warn",
                "label": f"原油 5日急変 ({oil_5d:+.1f}%)",
                "detail": "インフレ・地政学ショックの可能性。急変動に注意。",
            }
        )

    # 4. 全面円高警戒（4H 9通貨ランキングで JPY が1〜2位）
    ccy_rank = [c["ccy"] for c in snap_4h["ccy_ranking"]]
    if "JPY" in ccy_rank[:2]:
        jpy_pos = ccy_rank.index("JPY") + 1
        warnings.append(
            {
                "code": "JPY_SURGE",
                "severity": "warn",
                "label": f"全面円高警戒 (JPY {jpy_pos}位)",
                "detail": "4時間足9通貨強弱で円が上位。クロス円買い・逆張りは慎重に。",
            }
        )

    # 5. VIX高水準
    if vix_val is not None and vix_val >= 25.0:
        warnings.append(
            {
                "code": "VIX_HIGH",
                "severity": "danger",
                "label": f"VIX警戒 ({vix_val:.1f})",
                "detail": "株式市場の恐怖指数が25超。急落・ボラ拡大に警戒。",
            }
        )

    return warnings


# ─────────────────────────────────────────
# 履歴CSV追記（重複排除付き）
# ─────────────────────────────────────────
CSV_COLUMNS = [
    "bar_time_utc",
    "bar_time_jst",
    "logged_at_jst",
    "vix",
    "primary_quadrant",
    "warnings",
    "rollover_jumps",
    "p1_x", "p1_y",
    "p2_x", "p2_y",
    "p3_x", "p3_y",
    "p4_x", "p4_y",
    "ES_x", "NQ_x", "BTC_x", "ZN_x", "ZT_x", "GC_x", "CL_x", "HG_x", "DX_x",
    "USD_s", "JPY_s", "EUR_s", "GBP_s", "AUD_s", "NZD_s", "CAD_s", "MXN_s", "CHF_s",
]


def append_history_csv(
    csv_path: Path,
    snap: Dict[str, Any],
    vix_val: Optional[float],
    warnings: List[Dict[str, Any]],
    logged_at_jst: str,
) -> bool:
    bar_utc = snap["bar_time_utc"]
    existing_keys = set()
    file_exists = csv_path.exists() and csv_path.stat().st_size > 0

    if file_exists:
        with open(csv_path, "r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                if row.get("bar_time_utc"):
                    existing_keys.add(row["bar_time_utc"])

    if bar_utc in existing_keys:
        return False

    def last_xy(panel_key: str) -> Tuple[Optional[float], Optional[float]]:
        pts = snap["maps"].get(panel_key, [])
        if not pts:
            return None, None
        return pts[-1].get("x"), pts[-1].get("y")

    p1x, p1y = last_xy("panel1_macro")
    p2x, p2y = last_xy("panel2_dollar_infl")
    p3x, p3y = last_xy("panel3_quality")
    p4x, p4y = last_xy("panel4_fx")

    regime = classify_regime({"x": p1x, "y": p1y} if (p1x is not None and p1y is not None) else None)
    asset_x = {r["key"]: (None if r["stale"] else r["x"]) for r in snap["ranking"]}
    ccy_s = {c["ccy"]: c["s"] for c in snap["ccy_ranking"]}

    row_dict = {
        "bar_time_utc": bar_utc,
        "bar_time_jst": snap["bar_time_jst"],
        "logged_at_jst": logged_at_jst,
        "vix": safe_round(vix_val, 2),
        "primary_quadrant": regime["primary_quadrant"],
        "warnings": "|".join(w["code"] for w in warnings),
        "rollover_jumps": "|".join(snap.get("rollover_jumps", [])),
        "p1_x": p1x, "p1_y": p1y,
        "p2_x": p2x, "p2_y": p2y,
        "p3_x": p3x, "p3_y": p3y,
        "p4_x": p4x, "p4_y": p4y,
    }
    for k in ("ES", "NQ", "BTC", "ZN", "ZT", "GC", "CL", "HG", "DX"):
        row_dict[f"{k}_x"] = asset_x.get(k)
    for c in CCY_LIST:
        row_dict[f"{c}_s"] = ccy_s.get(c)

    with open(csv_path, "a", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        if not file_exists:
            writer.writeheader()
        writer.writerow(row_dict)
    return True


# ─────────────────────────────────────────
# メイン処理
# ─────────────────────────────────────────
def main() -> int:
    parser = argparse.ArgumentParser(description="Market Flow Monitor fetcher")
    parser.add_argument("--mock", action="store_true", help="Use offline mock data instead of yfinance")
    args = parser.parse_args()

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    now_utc = pd.Timestamp.now(tz="UTC")
    now_jst_str = now_utc.tz_convert(JST).isoformat(timespec="minutes")

    try:
        if args.mock:
            print("[INFO] Running in --mock mode (offline synthetic data)")
            data_1h, data_1d, vix_val = generate_mock_data(now_utc)
        else:
            data_1h, data_1d, vix_val = fetch_yfinance_data()

        # 4H足は1H足からUTC基準でリサンプリング
        data_4h = {sym: resample_1h_to_4h(df) for sym, df in data_1h.items()}

        snap_1h = build_timeframe_snapshot("1h", data_1h, now_utc)
        snap_4h = build_timeframe_snapshot("4h", data_4h, now_utc)
        snap_1d = build_timeframe_snapshot("1d", data_1d, now_utc)

        p1_4h_cur = snap_4h["maps"]["panel1_macro"][-1] if snap_4h["maps"]["panel1_macro"] else None
        regime_4h = classify_regime(p1_4h_cur)
        warnings = evaluate_warnings(snap_4h, data_1d, vix_val, now_utc)

        vix_level = "unknown"
        if vix_val is not None:
            vix_level = "danger" if vix_val >= 25.0 else ("warn" if vix_val >= 20.0 else "normal")

        # 5日変化率（参考メトリクス）
        dxy_5d = safe_round(compute_5d_pct_change(data_1d.get(DXY_TICKER), now_utc), 2)
        oil_5d = safe_round(compute_5d_pct_change(data_1d.get("CL=F"), now_utc), 2)

        payload = {
            "schema_version": "1.0",
            "mode": "mock" if args.mock else "live",
            "updated_at_jst": now_jst_str,
            "vix": {"value": safe_round(vix_val, 2), "level": vix_level},
            "metrics_5d": {"dxy_pct": dxy_5d, "oil_pct": oil_5d},
            "regime": regime_4h,
            "warnings": warnings,
            "timeframes": {
                "1h": snap_1h,
                "4h": snap_4h,
                "1d": snap_1d,
            },
        }

        with open(LATEST_JSON_PATH, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

        # 履歴CSV追記（1H / 4H / 1D）
        a1 = append_history_csv(DATA_DIR / "history_1h.csv", snap_1h, vix_val, warnings, now_jst_str)
        a4 = append_history_csv(DATA_DIR / "history_4h.csv", snap_4h, vix_val, warnings, now_jst_str)
        ad = append_history_csv(DATA_DIR / "history_1d.csv", snap_1d, vix_val, warnings, now_jst_str)

        print(f"[OK] Saved {LATEST_JSON_PATH}")
        print(f"[OK] History appended -> 1h:{a1}, 4h:{a4}, 1d:{ad}")
        print(f"[OK] Regime(4H): {regime_4h['label_ja']} | VIX: {vix_val} | Warnings: {len(warnings)}")
        return 0

    except Exception as exc:
        print(f"[ERROR] Fetch/compute failed: {exc}", file=sys.stderr)
        if LATEST_JSON_PATH.exists():
            print("[WARN] Keeping previous valid data/latest.json as fallback.", file=sys.stderr)
            return 0
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
