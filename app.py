# -*- coding: utf-8 -*-
"""
上市公司财务分析系统（单文件版）

功能说明：
  1. 财务趋势分析 —— 输入股票代码，自动拉取财报并计算 12 项财务指标，
     按「偿债能力 / 营运能力 / 盈利能力」三大维度展示：
       - 最新一期指标数值
       - 各指标近 N 年（支持自定义年份 / 年份区间）变化折线图
       - 趋势方向判定与文字结论
  2. 财务同业比较 —— 按公司所属行业取同行业上市公司，横向对比各项指标，
     计算行业均值 / 中位数 / 排名 / 分位，输出对标表与三大维度文字结论。

技术栈：Python + Streamlit + Plotly + Pandas + NumPy，数据来源 Tushare Pro。

运行方式：
    pip install streamlit plotly pandas numpy requests
    streamlit run app.py

说明：本文件为单文件汇总版，数据获取通过 HTTP 直连 Tushare 接口实现，
      Token 已内置，可直接运行。
"""
from __future__ import annotations

import sys
import os
import time
import types
import warnings
import datetime as _dt

import numpy as np
import pandas as pd
import requests
import streamlit as st
import plotly.graph_objects as go
import plotly.express as px
from plotly.subplots import make_subplots

# ============================================================================
# 一、Tushare 环境适配（HTTP 直连，无需官方 tushare 库）
# ============================================================================
API_URL = "http://api.tushare.pro"


class _ProShim:
    def __init__(self, token):
        self.token = token

    def _call(self, api_name, **kwargs):
        fields = kwargs.pop("fields", "")
        params = {k: v for k, v in kwargs.items() if v is not None}
        payload = {
            "api_name": api_name,
            "token": self.token,
            "params": params,
            "fields": fields,
        }
        last_err = None
        for attempt in range(3):
            try:
                resp = requests.post(API_URL, json=payload, timeout=30)
                resp.raise_for_status()
                j = resp.json()
                if j.get("code") != 0:
                    raise RuntimeError(f"Tushare 接口 {api_name} 返回错误：{j.get('msg', j.get('code'))}")
                data = j.get("data") or {}
                cols = data.get("fields", [])
                items = data.get("items", [])
                return pd.DataFrame(items, columns=cols)
            except Exception as e:  # noqa
                last_err = e
                time.sleep(0.3 * (attempt + 1))
        raise RuntimeError(f"Tushare 接口 {api_name} 请求失败：{last_err}")

    def balancesheet(self, **kw):
        return self._call("balancesheet", **kw)

    def income(self, **kw):
        return self._call("income", **kw)

    def cashflow(self, **kw):
        return self._call("cashflow", **kw)

    def stock_basic(self, **kw):
        return self._call("stock_basic", **kw)

    def __getattr__(self, api_name):
        def _fn(**kw):
            return self._call(api_name, **kw)
        return _fn


def _ensure_tushare():
    try:
        import tushare  # noqa: F401
        return "official"
    except ImportError:
        mod = types.ModuleType("tushare")
        mod.pro_api = lambda token=None: _ProShim(token)
        mod.__doc__ = "tushare HTTP compat shim"
        sys.modules["tushare"] = mod
        return "shim"


# ============================================================================
# 二、Token 配置（已内置，无需外部配置）
# ============================================================================
TUSHARE_TOKEN = "334411a809f158efe5aa7114b693a14cdf0ee1e90dcf3d3d98c3858a"
os.environ["TUSHARE_TOKEN"] = TUSHARE_TOKEN


def _get_token() -> str:
    return os.environ.get("TUSHARE_TOKEN", "") or TUSHARE_TOKEN


def _init_pro():
    """初始化 Tushare pro 接口：优先官方库，失败自动切换 HTTP 直连兼容层。"""
    token = _get_token()
    if not token:
        return None, "未找到 Tushare token"
    # 确保兼容层已注入（未安装官方 tushare 时，import 也能成功）
    _ensure_tushare()
    try:
        import tushare as ts
        pro = ts.pro_api(token)
        # 简单验证官方库可用
        return pro, ""
    except Exception:
        # 官方库不可用（未安装/依赖缺失如 six），回退到 HTTP 直连兼容层
        return _ProShim(token), ""


# ============================================================================
# 三、指标口径与常量
# ============================================================================
METRIC_GROUPS = {
    "偿债能力": ["流动比率", "速动比率", "利息保障倍数", "资产负债率"],
    "营运能力": ["应收账款周转率", "存货周转率", "总资产周转率"],
    "盈利能力": ["ROE", "销售净利率", "总资产收益率", "毛利率", "营业利润率"],
}
ALL_METRICS = [m for g in METRIC_GROUPS.values() for m in g]

METRIC_DIRECTION = {
    "流动比率": "higher",
    "速动比率": "higher",
    "利息保障倍数": "higher",
    "资产负债率": "lower",
    "应收账款周转率": "higher",
    "存货周转率": "higher",
    "总资产周转率": "higher",
    "ROE": "higher",
    "销售净利率": "higher",
    "总资产收益率": "higher",
    "毛利率": "higher",
    "营业利润率": "higher",
}

BALANCE_COLS = [
    "total_assets", "total_cur_assets", "total_cur_liab", "total_liab",
    "inventories", "prepayment", "accounts_receiv",
    "total_hldr_eqy_exc_min_int", "total_hldr_eqy_inc_min_int",
]
INCOME_COLS = [
    "revenue", "oper_cost", "operate_profit", "total_profit",
    "n_income", "n_income_attr_p", "ebit", "fin_exp_int_exp", "fin_exp",
]
CASHFLOW_COLS = ["n_cashflow_act", "c_fr_sale_sg"]
RAW_KEY_COLS = ["ts_code", "year", "end_date", "ann_date"]
RAW_ALL_COLS = RAW_KEY_COLS + BALANCE_COLS + INCOME_COLS + CASHFLOW_COLS


# ============================================================================
# 四、通用工具
# ============================================================================
def _empty_df(message: str = "") -> pd.DataFrame:
    df = pd.DataFrame()
    df.attrs["message"] = message
    return df


def _safe_div(num, den):
    num = pd.to_numeric(num, errors="coerce")
    den = pd.to_numeric(den, errors="coerce")
    den = den.replace(0, np.nan)
    return num / den


def _mean_of(a, b):
    a = pd.to_numeric(a, errors="coerce")
    b = pd.to_numeric(b, errors="coerce")
    return (a + b) / 2.0


def _target_years(n_years: int = 5):
    n_years = int(n_years) if n_years else 5
    latest = _dt.date.today().year - 1
    years = list(range(latest - n_years + 1, latest + 1))
    fetch_years = [years[0] - 1] + years
    return years, fetch_years


def parse_year_range(year_spec, default_years=None):
    """解析年份或年份区间，返回 (年份升序列表, 错误信息)。"""
    if default_years is None:
        default_years = _target_years()[0]
    if year_spec is None:
        return default_years, ""
    if isinstance(year_spec, str) and not year_spec.strip():
        return default_years, ""

    cur_year = _dt.date.today().year
    lo_bound, hi_bound = 1990, cur_year
    raw = str(year_spec).strip()

    try:
        for sep in ("～", "~", "－", "—", "至", "到"):
            raw = raw.replace(sep, "-")

        if any(ch in raw for ch in (",", "，", "、")):
            parts = [x for x in raw.replace("，", ",").replace("、", ",").split(",") if x.strip()]
            years = []
            for part in parts:
                part = part.strip()
                if "-" in part:
                    sub, err = parse_year_range(part, default_years)
                    if err:
                        return [], err
                    years.extend(sub)
                else:
                    y = int(part)
                    if not (lo_bound <= y <= hi_bound):
                        return [], f"年份 {part} 超出可分析范围（{lo_bound}-{hi_bound}）"
                    years.append(y)
            if not years:
                return [], "未解析出有效年份"
            return sorted(set(years)), ""

        if "-" in raw:
            a, b = raw.split("-", 1)
            a, b = a.strip(), b.strip()
            if not a or not b:
                return [], f"年份区间格式有误：'{year_spec}'，请使用如 '2019-2023'"
            y1, y2 = int(a), int(b)
            if not (lo_bound <= y1 <= hi_bound) or not (lo_bound <= y2 <= hi_bound):
                return [], f"年份区间 '{year_spec}' 超出可分析范围（{lo_bound}-{hi_bound}）"
            if y1 > y2:
                y1, y2 = y2, y1
            return list(range(y1, y2 + 1)), ""

        y = int(raw)
        if not (lo_bound <= y <= hi_bound):
            return [], f"年份 {raw} 超出可分析范围（{lo_bound}-{hi_bound}）"
        return [y], ""
    except (ValueError, TypeError):
        return [], f"无法识别的年份输入：'{year_spec}'，请使用如 '2022' 或 '2019-2023'"


def _dedup_annual(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()
    df = df.copy()
    if "end_date" not in df.columns:
        return pd.DataFrame()
    df["end_date"] = df["end_date"].astype(str)
    df = df[df["end_date"].str.endswith("1231")].copy()
    if df.empty:
        return df
    sort_keys = []
    if "update_flag" in df.columns:
        df["_uf"] = pd.to_numeric(df["update_flag"], errors="coerce").fillna(0)
        sort_keys.append("_uf")
    for c in ("ann_date", "f_ann_date"):
        if c in df.columns:
            df[c] = df[c].astype(str)
            sort_keys.append(c)
    if sort_keys:
        df = df.sort_values(sort_keys, ascending=True, na_position="first")
    df = df.drop_duplicates(subset=["end_date"], keep="last")
    df["year"] = df["end_date"].str[:4].astype(int)
    df = df.sort_values("year").reset_index(drop=True)
    return df


def _fetch_statement(pro, api_name: str, ts_code: str, fetch_years: list, cols: list):
    frames = []
    for y in fetch_years:
        period = f"{y}1231"
        try:
            part = getattr(pro, api_name)(ts_code=ts_code, period=period)
        except Exception as e:
            return pd.DataFrame(), f"调用 {api_name}({period}) 失败：{e}"
        if part is not None and not part.empty:
            keep = ["ts_code", "end_date", "ann_date", "update_flag"]
            keep += [c for c in cols if c in part.columns]
            keep = list(dict.fromkeys([c for c in keep if c in part.columns]))
            frames.append(part[keep].copy())
    if not frames:
        return pd.DataFrame(), ""
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="The behavior of DataFrame concatenation with empty or all-NA entries")
        raw = pd.concat(frames, ignore_index=True)
    raw = _dedup_annual(raw)
    keep = ["ts_code", "end_date", "year", "ann_date"]
    keep += [c for c in cols if c in raw.columns]
    keep = list(dict.fromkeys(keep))
    out = raw[keep].copy()
    for c in cols:
        if c in out.columns:
            out[c] = pd.to_numeric(out[c], errors="coerce")
    return out, ""


def get_fin_raw_data(ts_code: str, n_years: int = 5, year_spec=None):
    if not isinstance(ts_code, str) or not ts_code.strip():
        return _empty_df("股票代码为空：请传入标准 ts_code，如 '600887.SH'")
    ts_code = ts_code.strip().upper()

    pro, err = _init_pro()
    if err:
        return _empty_df(err)

    if year_spec is not None:
        target_years, yerr = parse_year_range(year_spec)
        if yerr:
            return _empty_df(yerr)
        fetch_years = [min(target_years) - 1] + target_years
    else:
        target_years, fetch_years = _target_years(n_years)

    df_bal, err = _fetch_statement(pro, "balancesheet", ts_code, fetch_years, BALANCE_COLS)
    if err:
        return _empty_df(err)
    df_inc, err = _fetch_statement(pro, "income", ts_code, fetch_years, INCOME_COLS)
    if err:
        return _empty_df(err)
    df_cash, err = _fetch_statement(pro, "cashflow", ts_code, fetch_years, CASHFLOW_COLS)
    if err:
        return _empty_df(err)

    if df_bal.empty and df_inc.empty and df_cash.empty:
        return _empty_df(
            f"未取到 {ts_code} 的年报数据：请检查股票代码是否正确，或 Tushare 积分是否足够调用三大报表接口"
        )

    base = df_bal if not df_bal.empty else df_inc
    merged = base[["ts_code", "end_date", "year"]].drop_duplicates().copy()
    for part in (df_bal, df_inc, df_cash):
        if part.empty:
            continue
        value_cols = [c for c in part.columns if c not in ("ts_code", "end_date", "year", "ann_date")]
        merged = merged.merge(
            part[["ts_code", "end_date"] + value_cols],
            on=["ts_code", "end_date"], how="outer",
        )
    ann = None
    for part in (df_bal, df_inc, df_cash):
        if not part.empty and "ann_date" in part.columns:
            ann = part[["end_date", "ann_date"]].drop_duplicates("end_date")
            break
    if ann is not None:
        merged = merged.merge(ann, on="end_date", how="left")

    merged["year"] = merged["end_date"].str[:4].astype(int)
    merged = merged.sort_values("year").reset_index(drop=True)
    cols = [c for c in RAW_ALL_COLS if c in merged.columns]
    merged = merged[cols]
    merged.attrs["message"] = ""
    merged.attrs["target_years"] = target_years
    return merged


def calc_fin_ratio(df_raw: pd.DataFrame):
    if df_raw is None or df_raw.empty:
        return _empty_df("原始数据表为空，无法计算指标")

    df = df_raw.copy()
    df["year"] = df["year"].astype(int)
    df = df.sort_values("year").reset_index(drop=True)
    idx = df.set_index("year")
    prev = idx.shift(1)
    ratio = pd.DataFrame(index=idx.index, columns=ALL_METRICS, dtype=float)

    def col(name, src=idx):
        return src[name] if name in src.columns else pd.Series(np.nan, index=idx.index)

    ratio["流动比率"] = _safe_div(col("total_cur_assets"), col("total_cur_liab"))
    ratio["速动比率"] = _safe_div(
        col("total_cur_assets") - col("inventories") - col("prepayment"),
        col("total_cur_liab"),
    )
    ebit = col("ebit")
    ebit_fallback = col("total_profit") + col("fin_exp_int_exp")
    ebit = ebit.fillna(ebit_fallback)
    ratio["利息保障倍数"] = _safe_div(ebit, col("fin_exp_int_exp"))
    ratio["资产负债率"] = _safe_div(col("total_liab"), col("total_assets"))

    ratio["应收账款周转率"] = _safe_div(
        col("revenue"), _mean_of(col("accounts_receiv"), col("accounts_receiv", prev))
    )
    ratio["存货周转率"] = _safe_div(
        col("oper_cost"), _mean_of(col("inventories"), col("inventories", prev))
    )
    ratio["总资产周转率"] = _safe_div(
        col("revenue"), _mean_of(col("total_assets"), col("total_assets", prev))
    )

    ratio["ROE"] = _safe_div(
        col("n_income_attr_p"),
        _mean_of(col("total_hldr_eqy_exc_min_int"), col("total_hldr_eqy_exc_min_int", prev)),
    )
    ratio["销售净利率"] = _safe_div(col("n_income"), col("revenue"))
    ratio["总资产收益率"] = _safe_div(
        col("n_income"), _mean_of(col("total_assets"), col("total_assets", prev))
    )
    ratio["毛利率"] = _safe_div(col("revenue") - col("oper_cost"), col("revenue"))
    ratio["营业利润率"] = _safe_div(col("operate_profit"), col("revenue"))

    target_years = df_raw.attrs.get("target_years", _target_years()[0])
    ratio = ratio[ratio.index.isin(target_years)].sort_index()
    ratio = ratio.replace([np.inf, -np.inf], np.nan)
    ratio.index.name = "year"
    ratio.attrs["message"] = ""
    return ratio


def get_ratio_table(ts_code: str, year_spec=None):
    raw = get_fin_raw_data(ts_code, year_spec=year_spec)
    if raw.empty:
        return raw
    return calc_fin_ratio(raw)


def _trend_direction(series: pd.Series) -> str:
    v = pd.to_numeric(series, errors="coerce").dropna()
    if len(v) < 2:
        return "数据不足"
    x = np.arange(len(v), dtype=float)
    slope = float(np.polyfit(x, v.values, 1)[0])
    span = float(v.max() - v.min())
    if span == 0:
        return "平稳"
    trend_ratio = abs(slope) * (len(v) - 1) / span
    if trend_ratio < 0.5:
        return "波动"
    return "上升" if slope > 0 else "下降"


def get_trend_data(df_ratio: pd.DataFrame, group_name: str):
    if group_name not in METRIC_GROUPS:
        return _empty_df(f"未知能力维度：'{group_name}'"), [], {}
    if df_ratio is None or df_ratio.empty:
        return _empty_df("指标表为空，无法生成趋势数据"), [], {}
    metrics = [m for m in METRIC_GROUPS[group_name] if m in df_ratio.columns]
    if not metrics:
        return _empty_df(f"指标表中缺少「{group_name}」的指标列"), [], {}
    trend = df_ratio[metrics].sort_index().copy()
    trend.index.name = "year"
    direction = {m: _trend_direction(trend[m]) for m in metrics}
    trend.attrs["message"] = ""
    trend.attrs["group"] = group_name
    trend.attrs["metrics"] = metrics
    trend.attrs["direction"] = direction
    return trend, metrics, direction


def get_trend_by_group(ts_code: str, group_name: str, year_spec=None):
    ratio = get_ratio_table(ts_code, year_spec=year_spec)
    if ratio.empty:
        return ratio
    trend, metrics, direction = get_trend_data(ratio, group_name)
    if trend.empty:
        return trend
    trend.attrs["years"] = [int(y) for y in trend.index.tolist()]
    return trend


# ============================================================================
# 五、同业比较数据层
# ============================================================================
_BASIC_CACHE = {}
_RATIO_CACHE = {}


def _get_basic() -> pd.DataFrame:
    if None in _BASIC_CACHE:
        return _BASIC_CACHE[None]
    pro, err = _init_pro()
    if err:
        return _empty_df(err)
    try:
        df = pro.stock_basic(
            exchange="", list_status="L",
            fields="ts_code,symbol,name,area,industry,market,list_date",
        )
    except Exception as e:
        return _empty_df(f"调用 stock_basic 失败：{e}")
    if df is None or df.empty:
        return _empty_df("stock_basic 返回空数据：请检查 token 积分与网络")
    df["industry"] = df["industry"].fillna("").astype(str)
    df["name"] = df["name"].astype(str).str.replace(" ", "", regex=False)
    _BASIC_CACHE[None] = df.reset_index(drop=True)
    return _BASIC_CACHE[None]


def _cached_ratio(ts_code: str, sleep_sec: float = 0.05) -> pd.DataFrame:
    code = ts_code.strip().upper()
    if code in _RATIO_CACHE:
        return _RATIO_CACHE[code]
    if sleep_sec and sleep_sec > 0:
        time.sleep(sleep_sec)
    ratio = get_ratio_table(code)
    _RATIO_CACHE[code] = ratio
    return ratio


def get_industry_list() -> pd.DataFrame:
    basic = _get_basic()
    if basic.empty:
        return basic
    valid = basic[basic["industry"] != ""]
    out = (valid.groupby("industry")["ts_code"].count()
           .sort_values(ascending=False).to_frame("公司数"))
    out.index.name = "行业"
    out.attrs["total_companies"] = len(basic)
    out.attrs["message"] = ""
    return out


def get_industry_members(industry: str) -> pd.DataFrame:
    if not isinstance(industry, str) or not industry.strip():
        return _empty_df("行业名为空")
    industry = industry.strip()
    basic = _get_basic()
    if basic.empty:
        return basic
    if industry not in set(basic["industry"]):
        return _empty_df(f"未找到行业 '{industry}'")
    cols = ["ts_code", "name", "area", "industry", "list_date"]
    out = basic.loc[basic["industry"] == industry, cols].sort_values("ts_code").reset_index(drop=True)
    out.attrs["industry"] = industry
    out.attrs["count"] = len(out)
    out.attrs["message"] = ""
    return out


def get_company_industry(ts_code: str) -> str:
    if not isinstance(ts_code, str) or not ts_code.strip():
        return ""
    basic = _get_basic()
    if basic.empty:
        return ""
    hit = basic.loc[basic["ts_code"] == ts_code.strip().upper(), "industry"]
    return str(hit.iloc[0]) if len(hit) else ""


def _pick_year(year=None):
    target_years = _target_years()[0]
    if year is None:
        return target_years[-1]
    year = int(year)
    if year not in target_years:
        return _empty_df(f"年份 {year} 不在口径范围 {target_years} 内")
    return year


def get_peer_ratio_panel(industry, year=None, max_companies=30, ts_codes=None,
                         sleep_sec=0.05, verbose=False):
    yr = _pick_year(year)
    if isinstance(yr, pd.DataFrame):
        return yr
    year = int(yr)

    name_map = {}
    if ts_codes is not None:
        if isinstance(ts_codes, str):
            ts_codes = [ts_codes]
        codes = [str(c).strip().upper() for c in ts_codes if str(c).strip()]
        industry_label = "自定义同业"
        basic = _get_basic()
        if not basic.empty:
            name_map = dict(zip(basic["ts_code"], basic["name"]))
    else:
        members = get_industry_members(industry)
        if members.empty:
            return members
        codes = members["ts_code"].tolist()
        name_map = dict(zip(members["ts_code"], members["name"]))
        industry_label = members.attrs["industry"]
        if max_companies and int(max_companies) > 0:
            codes = codes[:int(max_companies)]

    if not codes:
        return _empty_df("同业公司名单为空，无法构建各家指标面板")

    rows, failed = {}, []
    for i, code in enumerate(codes, 1):
        ratio = _cached_ratio(code, sleep_sec=sleep_sec)
        if ratio.empty or year not in ratio.index:
            failed.append(code)
            continue
        row = ratio.loc[year, ALL_METRICS].astype(float)
        row.name = code
        rows[code] = row

    if not rows:
        return _empty_df(
            f"{industry_label} 的 {len(codes)} 家公司均未取到 {year} 年报指标"
        )

    panel = pd.DataFrame.from_dict(rows, orient="index")[ALL_METRICS]
    panel.insert(0, "name", [name_map.get(c, c) for c in panel.index])
    panel.index.name = "ts_code"
    panel = panel.replace([np.inf, -np.inf], np.nan)
    panel.attrs["industry"] = industry_label
    panel.attrs["year"] = year
    panel.attrs["metrics"] = ALL_METRICS
    panel.attrs["direction"] = METRIC_DIRECTION
    panel.attrs["failed"] = failed
    panel.attrs["message"] = ""
    return panel


def summarize_panel(peer_panel: pd.DataFrame) -> pd.DataFrame:
    if peer_panel is None or peer_panel.empty:
        return _empty_df("指标面板为空，无法汇总行业统计")
    metrics = [m for m in ALL_METRICS if m in peer_panel.columns]
    data = peer_panel[metrics].apply(pd.to_numeric, errors="coerce")
    out = pd.DataFrame(index=metrics)
    out.index.name = "指标"
    out["均值"] = data.mean()
    out["中位数"] = data.median()
    out["最大值"] = data.max()
    out["最小值"] = data.min()
    out["标准差"] = data.std()
    out["有效样本数"] = data.count().astype(int)
    out.insert(0, "维度", [next(g for g, ms in METRIC_GROUPS.items() if m in ms) for m in metrics])
    out["方向"] = [METRIC_DIRECTION[m] for m in metrics]
    out.attrs["message"] = ""
    return out


def compare_with_industry(target_code, industry=None, year=None, peer_panel=None,
                          max_companies=30, sleep_sec=0.05, verbose=False):
    if not isinstance(target_code, str) or not target_code.strip():
        return _empty_df("目标公司代码为空")
    code = target_code.strip().upper()

    if peer_panel is None or peer_panel.empty:
        ind = industry or get_company_industry(code)
        if not ind:
            return _empty_df(f"未查到 {code} 的所属行业")
        panel = get_peer_ratio_panel(ind, year=year, max_companies=max_companies,
                                     sleep_sec=sleep_sec, verbose=verbose)
    else:
        panel = peer_panel.copy()
        ind = industry or panel.attrs.get("industry", "") or get_company_industry(code)

    if panel.empty:
        return panel
    if code not in panel.index:
        solo = get_peer_ratio_panel("", ts_codes=[code], year=panel.attrs.get("year"),
                                    sleep_sec=sleep_sec)
        if solo.empty:
            return _empty_df(f"目标公司 {code} 指标获取失败")
        panel = pd.concat([solo, panel], axis=0)
        panel = panel[~panel.index.duplicated(keep="first")]

    year = panel.attrs.get("year", "")
    metrics = [m for m in ALL_METRICS if m in panel.columns]
    data = panel[metrics].apply(pd.to_numeric, errors="coerce")
    n = len(data)
    summary = summarize_panel(panel)

    out = pd.DataFrame(index=metrics)
    out.index.name = "指标"
    out["维度"] = [next(g for g, ms in METRIC_GROUPS.items() if m in ms) for m in metrics]
    out["目标公司"] = data.loc[code, metrics]
    out["行业均值"] = summary.loc[metrics, "均值"]
    out["行业中位数"] = summary.loc[metrics, "中位数"]
    out["行业最大值"] = summary.loc[metrics, "最大值"]
    out["行业最小值"] = summary.loc[metrics, "最小值"]
    out["方向"] = [METRIC_DIRECTION[m] for m in metrics]

    ranks, pcts, conclusions = {}, {}, {}
    for m in metrics:
        s = data[m]
        v = s.get(code, np.nan)
        valid = s.dropna()
        direction = METRIC_DIRECTION[m]
        if pd.isna(v) or len(valid) < 2:
            ranks[m], pcts[m], conclusions[m] = np.nan, np.nan, "数据不足"
            continue
        score = valid if direction == "higher" else -valid
        my_score = v if direction == "higher" else -v
        ranks[m] = int((score > my_score).sum() + 1)
        pcts[m] = round(float((score < my_score).sum() + 0.5 * (score == my_score).sum()) / len(valid) * 100, 1)
        med = valid.median()
        if direction == "higher":
            cmp = "优于" if v > med else ("劣于" if v < med else "持平")
        else:
            cmp = "优于" if v < med else ("劣于" if v > med else "持平")
        conclusions[m] = cmp

    out["优势排名"] = pd.Series(ranks)
    out["共N家"] = n
    out["分位(%)"] = pd.Series(pcts)
    out["较均值偏离"] = (out["目标公司"] - out["行业均值"]) / out["行业均值"].replace(0, np.nan)
    out["较中位数偏离"] = (out["目标公司"] - out["行业中位数"]) / out["行业中位数"].replace(0, np.nan)
    out["对比结论"] = pd.Series(conclusions)
    out = out.replace([np.inf, -np.inf], np.nan)

    dim_conclusion = {}
    for group, ms in METRIC_GROUPS.items():
        cs = [conclusions.get(m, "数据不足") for m in ms if m in conclusions]
        n_good = cs.count("优于")
        n_bad = cs.count("劣于")
        n_valid = n_good + n_bad + cs.count("持平")
        if n_valid == 0:
            dim_conclusion[group] = "数据不足，无法判断"
        elif n_good > n_bad:
            dim_conclusion[group] = f"整体优于同业（{n_good}/{n_valid} 项优于行业中位数）"
        elif n_bad > n_good:
            dim_conclusion[group] = f"整体弱于同业（{n_bad}/{n_valid} 项劣于行业中位数）"
        else:
            dim_conclusion[group] = f"与同业基本持平（{n_good} 优 / {n_bad} 劣）"

    target_name = panel.loc[code, "name"] if "name" in panel.columns else code
    out.attrs.update({
        "target": code,
        "target_name": target_name,
        "industry": ind,
        "year": year,
        "n_peers": n,
        "dimension_conclusion": dim_conclusion,
        "summary": summary,
        "panel": panel,
        "message": "",
    })
    return out


# ============================================================================
# 六、网页层
# ============================================================================
st.set_page_config(
    page_title="上市公司财务分析",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown(
    """
    <style>
    .block-container { padding-top: 1.2rem; padding-bottom: 2rem; }
    h1 { color: #1f3a5f; font-weight: 700; }
    h2, h3 { color: #24476e; }
    .stMetric { background: #f4f7fb; border: 1px solid #e3ebf5; border-radius: 10px; padding: 10px 14px; }
    .stTabs [data-baseweb="tab-list"] { gap: 8px; }
    .stTabs [data-baseweb="tab"] { border-radius: 8px; padding: 8px 18px; }
    .small-note { color: #6b7b8c; font-size: 0.86rem; }
    </style>
    """,
    unsafe_allow_html=True,
)

PCT_METRICS = {"资产负债率", "ROE", "销售净利率", "总资产收益率", "毛利率", "营业利润率"}
GROUPS = list(METRIC_GROUPS.keys())


def fmt_val(v, metric, digits=2):
    if v is None or (isinstance(v, float) and (np.isnan(v) or np.isinf(v))):
        return "—"
    if pd.isna(v):
        return "—"
    return f"{v * 100:.{digits}f}%" if metric in PCT_METRICS else f"{v:.{digits}f}"


def metric_direction_note(metric, direction, span_label="所选区间"):
    lower_better = METRIC_DIRECTION.get(metric, "higher") == "lower"
    if direction in ("上升", "下降"):
        good = (direction == "下降") if lower_better else (direction == "上升")
        return f"{span_label}{direction}，{'整体变好' if good else '整体变差'}"
    if direction == "平稳":
        return f"{span_label}基本平稳"
    if direction == "波动":
        return f"{span_label}区间波动，无明显单向趋势"
    return "数据不足，无法判断趋势"


@st.cache_data(show_spinner="正在拉取财报数据…", ttl=3600)
def cached_ratio(ts_code, year_spec):
    df = get_ratio_table(ts_code, year_spec=year_spec)
    return df, dict(df.attrs)


@st.cache_data(show_spinner="正在生成趋势数据…", ttl=3600)
def cached_trend(ts_code, group, year_spec):
    df = get_trend_by_group(ts_code, group, year_spec=year_spec)
    return df, dict(df.attrs)


@st.cache_data(show_spinner="正在加载行业名单…", ttl=3600)
def cached_industry_list():
    df = get_industry_list()
    return df, dict(df.attrs)


@st.cache_data(show_spinner="正在查询公司所属行业…", ttl=3600)
def cached_company_industry(ts_code):
    return get_company_industry(ts_code)


@st.cache_data(show_spinner="正在拉取同业各家指标（可能需要数十秒）…", ttl=3600)
def cached_peer_panel(industry, year, max_companies):
    df = get_peer_ratio_panel(industry, year=year, max_companies=max_companies, sleep_sec=0.0)
    return df, dict(df.attrs)


@st.cache_data(show_spinner="正在计算同业对标…", ttl=3600)
def cached_compare(target_code, panel):
    df = compare_with_industry(target_code, peer_panel=panel)
    return df, dict(df.attrs)


def adaptive_cap(n_members: int) -> int:
    if n_members <= 30:
        return n_members
    if n_members <= 80:
        return 40
    return 50


# ============================================================================
# 侧边栏
# ============================================================================
st.sidebar.title("📊 上市公司财务分析")

st.sidebar.subheader("① 输入公司")
CODE_PRESETS = {
    "伊利股份 600887.SH": "600887.SH",
    "贵州茅台 600519.SH": "600519.SH",
}
preset = st.sidebar.selectbox("快捷示例", ["自定义代码"] + list(CODE_PRESETS.keys()))
if preset == "自定义代码":
    ts_code = st.sidebar.text_input("股票代码（标准格式）", value="600887.SH",
                                    help="如 600887.SH（伊利）、600519.SH（茅台），沪市 .SH / 深市 .SZ")
else:
    ts_code = st.sidebar.text_input("股票代码（标准格式）", value=CODE_PRESETS[preset])
ts_code = ts_code.strip().upper()

with st.sidebar:
    if ts_code:
        ind_of_code = cached_company_industry(ts_code)
        if ind_of_code:
            st.info(f"当前公司所属行业：**{ind_of_code}**")
        else:
            st.warning("未查到该公司所属行业，请确认代码是否正确")

st.title("上市公司财务分析")

tab_trend, tab_peer = st.tabs([
    "📈 财务趋势分析",
    "🏷️ 财务同业比较",
])


# ============================================================================
# 标签页 1：财务趋势分析
# ============================================================================
with tab_trend:
    st.subheader("财务趋势分析 · 单家公司财务趋势")
    group_t = st.radio("选择能力维度", GROUPS, horizontal=True, key="trend_group")

    st.markdown("#### 选择年份或年份区间")
    col_yr1, col_yr2 = st.columns([1, 3])
    with col_yr1:
        year_mode = st.radio(
            "分析方式", ["默认（近 5 年）", "自定义年份 / 区间"],
            horizontal=False, key="trend_year_mode",
        )
    with col_yr2:
        if year_mode == "默认（近 5 年）":
            year_spec = None
            st.info("将使用最近 5 个完整年度作为分析区间。")
        else:
            year_spec = st.text_input(
                "输入年份或年份区间",
                value="2019-2023",
                help="支持：单个年份如 2022；区间如 2019-2023（也可用 2019~2023 / 2019至2023）；"
                     "多个年份用逗号分隔如 2020,2021,2023。留空等同默认近 5 年。",
                key="trend_year_input",
            )

    ratio, ratio_attrs = cached_ratio(ts_code, year_spec)
    if ratio.empty:
        st.warning(ratio_attrs.get("message", "数据获取失败"))
    else:
        years = [int(y) for y in ratio.index.tolist()]
        span_label = f"{min(years)}–{max(years)} 年" if len(years) > 1 else f"{years[0]} 年"
        st.caption(
            f"数据区间：{min(years)}–{max(years)} 年报 · 共 {len(years)} 个年度 · 代码 {ts_code}"
        )

        st.markdown(f"#### 最新一期（{max(years)} 年）{group_t}指标")
        latest = ratio.loc[max(years), METRIC_GROUPS[group_t]]
        cards = st.columns(min(len(latest), 4))
        for i, (m, v) in enumerate(latest.items()):
            with cards[i % len(cards)]:
                st.metric(label=m, value=fmt_val(v, m))

        trend, trend_attrs = cached_trend(ts_code, group_t, year_spec)
        direction = trend_attrs.get("direction", {})
        metrics = METRIC_GROUPS[group_t]

        st.markdown(f"#### {group_t} · {span_label}变化趋势")
        n_cols = 2
        n_rows = int(np.ceil(len(metrics) / n_cols))
        fig = make_subplots(
            rows=n_rows, cols=n_cols,
            subplot_titles=[f"{m}　({direction.get(m, '—')})" for m in metrics],
            vertical_spacing=0.16, horizontal_spacing=0.12,
        )
        palette = px.colors.qualitative.D3
        for idx, m in enumerate(metrics):
            r, c = divmod(idx, n_cols)
            fig.add_trace(
                go.Scatter(
                    x=trend.index.astype(str), y=trend[m],
                    mode="lines+markers", name=m,
                    line=dict(color=palette[idx % len(palette)], width=2.5),
                    marker=dict(size=7),
                    hovertemplate=f"{m}: %{{y:.4f}}<extra></extra>",
                ),
                row=r + 1, col=c + 1,
            )
            fig.update_yaxes(title_text="", row=r + 1, col=c + 1)
            fig.update_xaxes(title_text="年份", row=r + 1, col=c + 1)
        fig.update_layout(height=320 * n_rows, showlegend=False,
                          margin=dict(t=50, b=30, l=40, r=20),
                          template="plotly_white")
        st.plotly_chart(fig, use_container_width=True)

        st.markdown(f"#### 趋势结论 · {group_t}")
        for m in metrics:
            note = metric_direction_note(m, direction.get(m, "数据不足"), span_label=span_label)
            st.write(f"- **{m}**（最新 {fmt_val(latest.get(m), m)}）：{note}")

        with st.expander("查看所选区间指标明细表"):
            show = ratio[[m for m in metrics]].copy()
            for m in metrics:
                show[m] = show[m].apply(lambda v, mm=m: fmt_val(v, mm))
            st.dataframe(show, use_container_width=True)


# ============================================================================
# 标签页 2：财务同业比较
# ============================================================================
with tab_peer:
    st.subheader("财务同业比较分析 · 同行业多家公司")

    inds, inds_attrs = cached_industry_list()
    if inds.empty:
        st.warning(inds_attrs.get("message", "行业名单加载失败"))
    else:
        ind_options = inds.index.tolist()
        default_ind = cached_company_industry(ts_code)
        if default_ind not in ind_options:
            default_ind = ind_options[0]
        industry = st.selectbox(
            "选择行业（默认跟随输入公司）", ind_options,
            index=ind_options.index(default_ind), key="peer_industry",
        )
        members = get_industry_members(industry)
        n_members = len(members)
        cap = adaptive_cap(n_members)
        st.caption(
            f"「{industry}」行业共 **{n_members}** 家在市公司，"
            f"按自适应上限取 **{min(cap, n_members)}** 家做全量统计。"
        )

        group_p = st.radio("选择能力维度", GROUPS, horizontal=True, key="peer_group")
        metric_p = st.selectbox(
            "选择要横向对比的指标", METRIC_GROUPS[group_p], key="peer_metric"
        )
        target_years = _target_years()[0]
        year_p = st.selectbox("对比年份", target_years[::-1], index=0, key="peer_year")

        panel, panel_attrs = cached_peer_panel(industry, int(year_p), cap)
        if panel.empty:
            st.warning(panel_attrs.get("message", "同业数据获取失败"))
        else:
            valid = panel[["name", metric_p]].copy()
            valid[metric_p] = pd.to_numeric(valid[metric_p], errors="coerce")
            valid = valid.dropna(subset=[metric_p]).sort_values(metric_p, ascending=False)
            top_options = {"Top 5": 5, "Top 7": 7, "Top 10": 10, "全部": len(valid)}
            top_choice = st.radio("图表展示家数", list(top_options.keys()), horizontal=True, index=1)
            k = top_options[top_choice]
            show_df = valid.head(k).copy()
            target_in = ts_code in show_df.index
            if not target_in and ts_code in valid.index:
                show_df = pd.concat([show_df, valid.loc[[ts_code]]])
            show_df = show_df.reset_index()

            median_v = float(valid[metric_p].median())
            mean_v = float(valid[metric_p].mean())
            colors = ["#c0392b" if c == ts_code else "#5b8db8" for c in show_df["ts_code"]]
            bar_fig = go.Figure()
            bar_fig.add_trace(go.Bar(
                x=show_df[metric_p], y=show_df["name"],
                orientation="h", marker_color=colors,
                text=[fmt_val(v, metric_p) for v in show_df[metric_p]],
                textposition="outside",
                hovertemplate="%{y}: %{x:.4f}<extra></extra>",
            ))
            bar_fig.add_vline(x=median_v, line_dash="dash", line_color="#e67e22",
                              annotation_text=f"中位数 {fmt_val(median_v, metric_p)}",
                              annotation_position="top left")
            bar_fig.add_vline(x=mean_v, line_dash="dot", line_color="#7f8c8d",
                              annotation_text=f"均值 {fmt_val(mean_v, metric_p)}",
                              annotation_position="bottom left")
            bar_fig.update_layout(
                title=f"{industry}行业（{year_p}）· {metric_p} 横向对比　🔴 目标公司",
                xaxis_title=metric_p, yaxis_title="",
                height=max(360, 34 * len(show_df) + 120),
                template="plotly_white", margin=dict(t=60, l=90, r=60, b=40),
            )
            st.plotly_chart(bar_fig, use_container_width=True)

            cmp, cmp_attrs = cached_compare(ts_code, panel)
            if cmp.empty:
                st.warning(cmp_attrs.get("message", "同业对标失败"))
            else:
                st.markdown(
                    f"#### 对标概览 · {cmp_attrs.get('target_name', ts_code)} "
                    f"vs {cmp_attrs.get('industry', industry)}（{cmp_attrs.get('year', year_p)}，"
                    f"共 {cmp_attrs.get('n_peers', len(panel))} 家）"
                )
                cols_show = ["维度", "目标公司", "行业均值", "行业中位数",
                             "优势排名", "共N家", "分位(%)", "对比结论"]
                disp = cmp[[c for c in cols_show if c in cmp.columns]].copy().astype(object)
                for m in disp.index:
                    for c in ("目标公司", "行业均值", "行业中位数"):
                        if c in disp.columns:
                            disp.loc[m, c] = fmt_val(disp.loc[m, c], m)
                st.dataframe(disp, use_container_width=True)

                st.markdown("#### 三大维度文字结论")
                for g, txt in cmp_attrs.get("dimension_conclusion", {}).items():
                    st.write(f"- **{g}**：{txt}")
