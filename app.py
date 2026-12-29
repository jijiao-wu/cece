# -*- coding: utf-8 -*-
"""
app.py —— 上市公司财务分析网页（完整合并版，可直接部署 GitHub / Streamlit Cloud）

本文件将小组三位成员的代码合并为一份自包含应用，无需额外模块即可运行：
  · 甲（finance_data）：三大报表取数、12 项财务指标计算、趋势方向与结论
  · 乙（finance_peer）：行业名单、同业各家指标面板、横向对标与三大维度文字结论
  · 丙（app / shim）：网页框架、标签页、选择器、图表展示与 Tushare HTTP 兼容层

功能：
  1. 财务趋势分析：单家公司近 5 年（可自选年份/区间），最新一期指标卡片 + 趋势折线图 + 文字结论
  2. 财务同业比较：按行业动态取同业，三大能力维度可切换横向对比指标，目标公司高亮 + 对标概览

本地运行：
    pip install -r requirements.txt
    streamlit run app.py

部署到 GitHub + Streamlit Cloud：
    把本目录推送到 GitHub 仓库，在 https://share.streamlit.io 关联该仓库并指定 app.py；
    如需使用自己的 Tushare token，在应用设置 → Secrets 中添加 TUSHARE_TOKEN = "你的token"。
"""
from __future__ import annotations

import os
import sys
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
# 0. Tushare Token 解析（优先级：Streamlit Secrets > 环境变量 > 内置兜底）
#    内置 token 保证「上传即可运行」；配置 Secrets/环境变量后会自动优先使用，
#    不再被内置 token 覆盖（修复原多文件版本的配置冲突）。
# ============================================================================
_BUILTIN_TUSHARE_TOKEN = "334411a809f158efe5aa7114b693a14cdf0ee1e90dcf3d3d98c3858a"
_token = os.environ.get("TUSHARE_TOKEN", "")
try:
    _secret_token = st.secrets.get("TUSHARE_TOKEN", "")
    if _secret_token:
        _token = str(_secret_token)
except Exception:
    pass
if not _token:
    _token = _BUILTIN_TUSHARE_TOKEN
os.environ["TUSHARE_TOKEN"] = _token

# ============================================================================
# 1. HTTP 兼容层：未安装 tushare 时注入轻量实现，直接用 HTTP 调 Tushare Pro
# ============================================================================
API_URL = "http://api.tushare.pro"
_GAP = 0.02  # 轻微节流，避免高频请求触发限频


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
        # 兜底：其他 tushare pro 接口同样支持
        def _fn(**kw):
            return self._call(api_name, **kw)
        return _fn


def ensure_tushare():
    """未安装 tushare 时注入兼容模块；已安装则原样保留。"""
    try:
        import tushare  # noqa: F401
        return "official"
    except ImportError:
        mod = types.ModuleType("tushare")
        mod.pro_api = lambda token=None: _ProShim(token)
        mod.__doc__ = "tushare HTTP compat shim (injected by finance app)"
        sys.modules["tushare"] = mod
        return "shim"

# 注入兼容层（若已安装官方 tushare 则原样保留）
ensure_tushare()
try:
    import tushare as ts
except ImportError:  # 兜底：确保 shim 已注入
    ts = sys.modules.get("tushare")

# ============================================================================
# 3. 甲 · 数据层（finance_data）：取数、清洗、12 项指标、趋势方向
# ============================================================================
# 一、常量与指标口径约定（写在这里方便丁核对公式与来源字段）
# ============================================================================

# 三大维度 -> 指标清单（按 ipynb 实际口径，共 12 项）
METRIC_GROUPS = {
    "偿债能力": ["流动比率", "速动比率", "利息保障倍数", "资产负债率"],
    "营运能力": ["应收账款周转率", "存货周转率", "总资产周转率"],
    "盈利能力": ["ROE", "销售净利率", "总资产收益率", "毛利率", "营业利润率"],
}

# 每个指标的公式与来源字段说明（丁核对用）
METRIC_FORMULAS = {
    # ---- 偿债能力 ----
    "流动比率": "流动资产合计 / 流动负债合计 = total_cur_assets / total_cur_liab",
    "速动比率": "(流动资产合计 - 存货 - 预付款项) / 流动负债合计 = (total_cur_assets - inventories - prepayment) / total_cur_liab",
    "利息保障倍数": "息税前利润 / 利息费用 = ebit / fin_exp_int_exp（ebit 缺失时退化为 (total_profit + fin_exp_int_exp) / fin_exp_int_exp）",
    "资产负债率": "负债合计 / 资产总计 = total_liab / total_assets",
    # ---- 营运能力（分母为平均余额 = (期初 + 期末) / 2）----
    "应收账款周转率": "营业收入 / 平均应收账款 = revenue / mean(accounts_receiv[期初,期末])",
    "存货周转率": "营业成本 / 平均存货 = oper_cost / mean(inventories[期初,期末])",
    "总资产周转率": "营业收入 / 平均总资产 = revenue / mean(total_assets[期初,期末])",
    # ---- 盈利能力 ----
    "ROE": "归母净利润 / 平均归母股东权益 = n_income_attr_p / mean(total_hldr_eqy_exc_min_int[期初,期末])",
    "销售净利率": "净利润 / 营业收入 = n_income / revenue",
    "总资产收益率": "净利润 / 平均总资产 = n_income / mean(total_assets[期初,期末])",
    "毛利率": "(营业收入 - 营业成本) / 营业收入 = (revenue - oper_cost) / revenue",
    "营业利润率": "营业利润 / 营业收入 = operate_profit / revenue",
}

# 原始表需要保留的科目（英文规范列名），按报表分组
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

# 原始表固定列顺序：标识列 + 各报表科目
RAW_KEY_COLS = ["ts_code", "year", "end_date", "ann_date"]
RAW_ALL_COLS = RAW_KEY_COLS + BALANCE_COLS + INCOME_COLS + CASHFLOW_COLS


# ============================================================================

# 二、Tushare 连接与通用工具
# ============================================================================

def _get_token() -> str:
    """读取 token：由顶部统一解析（Secrets > 环境变量 > 内置兜底）后写入环境变量。"""
    return os.environ.get("TUSHARE_TOKEN", "")


def _init_pro():
    """初始化 Tushare pro 接口；返回 (pro, error_msg)。"""
    token = _get_token()
    if not token:
        return None, "未找到 Tushare token：请设置环境变量 TUSHARE_TOKEN 或在 Streamlit Secrets 中配置"
    if ts is None:
        return None, "Tushare 接口不可用（HTTP 兼容层注入失败）"
    try:
        pro = ts.pro_api(token)
        return pro, ""
    except Exception as e:
        return None, f"初始化 Tushare 失败：{e}"


def _empty_df(message: str = "") -> pd.DataFrame:
    """返回带提示信息的空 DataFrame（异常统一出口）。"""
    df = pd.DataFrame()
    df.attrs["message"] = message
    if message:
        print("[finance_data] " + message)
    return df


def _safe_div(num, den):
    """安全除法：分母为 0 或缺失时返回 np.nan，不报错、不产生 inf。"""
    num = pd.to_numeric(num, errors="coerce")
    den = pd.to_numeric(den, errors="coerce")
    den = den.replace(0, np.nan)
    return num / den


def _mean_of(a, b):
    """两期平均值：(a + b) / 2，任一缺失则为 NaN。"""
    a = pd.to_numeric(a, errors="coerce")
    b = pd.to_numeric(b, errors="coerce")
    return (a + b) / 2.0


def _target_years(n_years: int = 5):
    """
    计算目标年度列表（最近 n_years 个完整年度）。
    现在为 2026 年，最近完整年报为 2025 年报，故为 2021-2025。
    返回 (目标年份升序列表, 含前置年的拉取年份列表)。
    """
    n_years = int(n_years) if n_years else 5
    latest = _dt.date.today().year - 1  # 上年度年报为最新完整年度
    years = list(range(latest - n_years + 1, latest + 1))  # 如 2021..2025
    fetch_years = [years[0] - 1] + years                    # 多取 1 年作期初
    return years, fetch_years


def parse_year_range(year_spec, default_years=None):
    """
    解析用户输入的「年份」或「年份区间」，返回目标年份升序列表。

    支持的输入格式（自动容错）：
      1. 单个年份：         '2022' 或 2022
      2. 年份区间（连字符）：'2019-2023'、'2019~2023'、'2019～2023'、'2019至2023'
      3. 空 / None：        返回默认近 5 年
      4. 逗号分隔多个年份： '2020,2021,2023'

    校验规则：年份须在 1990 ~ 当前年 之间；区间起止颠倒自动交换；结果去重升序。
    返回 (years_list, error_msg)；years_list 为空且 error_msg 非空表示解析失败。
    """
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
    """
    筛选年报 + 处理重复财报：
      1) 只保留 end_date 以 1231 结尾的年报；
      2) 优先保留 update_flag=1（修正后最新版），其次按公告日期取最新；
      3) 每个 end_date 只留一行，按年份升序排列。
    """
    if df is None or df.empty:
        return pd.DataFrame()
    df = df.copy()
    if "end_date" not in df.columns:
        return pd.DataFrame()

    df["end_date"] = df["end_date"].astype(str)
    df = df[df["end_date"].str.endswith("1231")].copy()
    if df.empty:
        return df

    # 排序键：update_flag 升序（1 排最后）、ann_date / f_ann_date 升序（最新排最后）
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
    """按年度逐期拉取单张报表，返回合并后的规范 DataFrame；失败返回 (df, err)。"""
    frames = []
    for y in fetch_years:
        period = f"{y}1231"
        try:
            part = getattr(pro, api_name)(ts_code=ts_code, period=period)
        except Exception as e:
            return pd.DataFrame(), f"调用 {api_name}({period}) 失败：{e}"
        if part is not None and not part.empty:
            # 先只保留需要的列，避免 concat 大量全空列触发 pandas 警告
            keep = ["ts_code", "end_date", "ann_date", "update_flag"]
            keep += [c for c in cols if c in part.columns]
            keep = list(dict.fromkeys([c for c in keep if c in part.columns]))
            frames.append(part[keep].copy())
    if not frames:
        return pd.DataFrame(), ""

    with warnings.catch_warnings():
        # pandas 2.x 对拼接含全空列的帧给出 FutureWarning，此处属预期行为
        warnings.filterwarnings("ignore", message="The behavior of DataFrame concatenation with empty or all-NA entries")
        raw = pd.concat(frames, ignore_index=True)
    raw = _dedup_annual(raw)
    keep = ["ts_code", "end_date", "year", "ann_date"]
    keep += [c for c in cols if c in raw.columns]
    keep = list(dict.fromkeys(keep))  # 去重保序
    out = raw[keep].copy()
    for c in cols:
        if c in out.columns:
            out[c] = pd.to_numeric(out[c], errors="coerce")
    return out, ""


# ============================================================================

# 三、取数：get_fin_raw_data（内部函数）与对外 get_raw_fin
# ============================================================================

def get_fin_raw_data(ts_code: str, n_years: int = 5, year_spec=None):
    """
    取数 + 清洗 + 合并成一张规范原始宽表（含前置年，供指标计算取期初余额）。
    固定列：ts_code, year, end_date, ann_date, 各原始科目（英文列名），按 year 升序。
    参数：
        n_years    默认取最近 n_years 个完整年度（当 year_spec 为空时生效）
        year_spec  可选，用户指定的年份或年份区间（如 '2022' / '2019-2023'），
                   传入后覆盖 n_years 的默认逻辑；支持 parse_year_range 的所有格式。
    异常返回空 DataFrame + attrs['message']。
    """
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
        fetch_years = [min(target_years) - 1] + target_years  # 多取 1 年作期初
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

    # 以资产负债表的主键为基准做外连接，避免某张表个别年份缺失导致丢年
    base = df_bal if not df_bal.empty else df_inc
    merged = base[["ts_code", "end_date", "year"]].drop_duplicates().copy()
    for part in (df_bal, df_inc, df_cash):
        if part.empty:
            continue
        value_cols = [c for c in part.columns if c not in ("ts_code", "end_date", "year", "ann_date")]
        merged = merged.merge(
            part[["ts_code", "end_date"] + value_cols],
            on=["ts_code", "end_date"],
            how="outer",
        )
    # 补 ann_date（取三张表中任一非空值）
    ann = None
    for part in (df_bal, df_inc, df_cash):
        if not part.empty and "ann_date" in part.columns:
            ann = part[["end_date", "ann_date"]].drop_duplicates("end_date")
            break
    if ann is not None:
        merged = merged.merge(ann, on="end_date", how="left")

    merged["year"] = merged["end_date"].str[:4].astype(int)
    merged = merged.sort_values("year").reset_index(drop=True)

    # 固定列顺序（存在的列）
    cols = [c for c in RAW_ALL_COLS if c in merged.columns]
    merged = merged[cols]

    # 年份不足提示（不中断，保留已有数据）
    have = sorted(merged["year"].unique().tolist())
    missing = [y for y in target_years if y not in have]
    if missing:
        print(f"[finance_data] 提示：{ts_code} 缺少年度 {missing}，仅返回已有的 {len(have)} 个年度")

    merged.attrs["message"] = ""
    merged.attrs["target_years"] = target_years
    return merged


def get_raw_fin(ts_code: str):
    """
    【对外主函数 1】原始财报数据。
    返回最近 5 个完整年度（年报）的规范宽表：
        ts_code, year, end_date, ann_date, 各原始科目（英文列名）
    按 year 升序；异常返回空 DataFrame + attrs['message']。
    """
    df = get_fin_raw_data(ts_code)
    if df.empty:
        return df
    target_years = df.attrs.get("target_years", _target_years()[0])
    out = df[df["year"].isin(target_years)].copy().reset_index(drop=True)
    out.attrs["message"] = ""
    return out


# ============================================================================

# 四、指标计算：calc_fin_ratio（内部函数）与对外 get_ratio_table
# ============================================================================

def calc_fin_ratio(df_raw: pd.DataFrame):
    """
    接收 get_fin_raw_data 的规范原始表（含前置年），逐年计算 12 项指标。
    返回宽表 df_ratio：index=year，列=12 项指标，仅含最近 5 年，按年份升序。
    分母为 0 或缺失时填 np.nan，不报错、不产生 inf。
    """
    if df_raw is None or df_raw.empty:
        return _empty_df("原始数据表为空，无法计算指标")

    df = df_raw.copy()
    df["year"] = df["year"].astype(int)
    df = df.sort_values("year").reset_index(drop=True)
    idx = df.set_index("year")

    # 取「上期（上一年）」余额，用于计算平均余额；不存在则为 NaN
    prev = idx.shift(1)
    all_metrics = [m for group in METRIC_GROUPS.values() for m in group]
    ratio = pd.DataFrame(index=idx.index, columns=all_metrics, dtype=float)

    def col(name, src=idx):
        return src[name] if name in src.columns else pd.Series(np.nan, index=idx.index)

    # ---- 偿债能力 ----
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

    # ---- 营运能力（平均余额 = (期初 + 期末) / 2）----
    ratio["应收账款周转率"] = _safe_div(
        col("revenue"), _mean_of(col("accounts_receiv"), col("accounts_receiv", prev))
    )
    ratio["存货周转率"] = _safe_div(
        col("oper_cost"), _mean_of(col("inventories"), col("inventories", prev))
    )
    ratio["总资产周转率"] = _safe_div(
        col("revenue"), _mean_of(col("total_assets"), col("total_assets", prev))
    )

    # ---- 盈利能力 ----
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

    # 只保留最近 5 个目标年度（前置年仅用于算期初，不进结果）
    target_years = df_raw.attrs.get("target_years", _target_years()[0])
    ratio = ratio[ratio.index.isin(target_years)].sort_index()
    ratio = ratio.replace([np.inf, -np.inf], np.nan)
    ratio.index.name = "year"
    ratio.attrs["message"] = ""
    return ratio


def get_ratio_table(ts_code: str, year_spec=None):
    """
    【对外主函数 2】指标表（固定格式）。
    返回宽表 DataFrame：index=year，列=12 项指标，按年份升序。
    参数：
        year_spec  可选，用户指定的年份或年份区间（如 '2022' / '2019-2023'）；
                   为空时默认最近 5 个完整年度。
    异常返回空 DataFrame + attrs['message']。
    """
    raw = get_fin_raw_data(ts_code, year_spec=year_spec)
    if raw.empty:
        return raw
    return calc_fin_ratio(raw)


def get_latest_metric(df_ratio: pd.DataFrame, selected_group: str):
    """
    最新一期指标提取：输入维度（偿债能力/营运能力/盈利能力），
    返回最新一年该维度下各指标数值（Series，index=指标名称，value=指标值）。
    用于网页「先展示最新一期指标数字」。
    """
    if selected_group not in METRIC_GROUPS:
        return _empty_df(f"未知能力维度：'{selected_group}'，可选 {list(METRIC_GROUPS.keys())}")
    if df_ratio is None or df_ratio.empty:
        return _empty_df("指标表为空，无法提取最新一期指标")

    cols = [m for m in METRIC_GROUPS[selected_group] if m in df_ratio.columns]
    if not cols:
        return _empty_df(f"指标表中缺少「{selected_group}」的指标列")

    latest_year = df_ratio.index.max()
    s = df_ratio.loc[latest_year, cols].copy()
    s.name = int(latest_year)
    s.attrs["year"] = int(latest_year)
    s.attrs["group"] = selected_group
    s.attrs["message"] = ""
    return s


# ============================================================================

# 五、趋势分析逻辑：get_trend_data（内部函数）与对外 get_trend_by_group
# ============================================================================

def _trend_direction(series: pd.Series) -> str:
    """
    趋势方向辅助判断（可选加分项）：'上升' / '下降' / '波动' / '平稳' / '数据不足'。
    用近 5 年线性斜率与波动幅度判断，返回给前端展示文字结论。
    """
    v = pd.to_numeric(series, errors="coerce").dropna()
    if len(v) < 2:
        return "数据不足"
    x = np.arange(len(v), dtype=float)
    slope = float(np.polyfit(x, v.values, 1)[0])
    span = float(v.max() - v.min())
    if span == 0:
        return "平稳"
    # 线性趋势解释度：|斜率|*(n-1) 相对整体波动范围
    trend_ratio = abs(slope) * (len(v) - 1) / span
    if trend_ratio < 0.5:
        return "波动"
    return "上升" if slope > 0 else "下降"


def get_trend_data(df_ratio: pd.DataFrame, group_name: str):
    """
    趋势数据整理（内部逻辑函数）：
    过滤出该维度下所有指标 + 对应年份、数值，整理成适合绘图的宽表
    （index=年份，每列一个指标）。
    返回 (trend_df, metrics_list, direction_dict)。
    """
    if group_name not in METRIC_GROUPS:
        return _empty_df(f"未知能力维度：'{group_name}'，可选 {list(METRIC_GROUPS.keys())}"), [], {}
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
    """
    【对外主函数 3】某能力维度的趋势数据，用于画折线图。
    参数：
        ts_code    标准代码，如 '600887.SH'
        group_name '偿债能力' / '营运能力' / '盈利能力'
        year_spec  可选，用户指定的年份或年份区间（如 '2022' / '2019-2023'）；
                   为空时默认近 5 年。
    返回 DataFrame：index=year，列=该维度全部指标，按年份升序。
    附带信息（df.attrs）：
        'metrics'   -> 指标名称列表（供绘图图例）
        'direction' -> {指标名: '上升/下降/波动/平稳/数据不足'}（供文字结论）
        'group'     -> 维度名
        'years'     -> 实际用于分析的年份列表
        'message'   -> 异常提示（正常为空字符串）
    异常返回空 DataFrame + attrs['message']。
    """
    ratio = get_ratio_table(ts_code, year_spec=year_spec)
    if ratio.empty:
        return ratio
    trend, metrics, direction = get_trend_data(ratio, group_name)
    if trend.empty:
        return trend
    trend.attrs["years"] = [int(y) for y in trend.index.tolist()]
    return trend

# ============================================================================
# 4. 乙 · 同业层（finance_peer）：行业名单、同业面板、横向对标
# ============================================================================
# 指标方向：'higher' 数值越高越好；'lower' 数值越低越好
# 用于横向比较时的「优于/劣于」判定与优势排名（资产负债率越低越稳健，其余越高越好）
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

# 进程内缓存：同一行业/同一公司的重复查询不反复消耗 Tushare 积分
_BASIC_CACHE = {}   # key: None -> 全部上市股票基础信息
_RATIO_CACHE = {}   # key: ts_code -> 甲的 get_ratio_table 结果


# ============================================================================

# 一、通用工具
# ============================================================================

def _msg_or_empty(df: pd.DataFrame, message: str) -> pd.DataFrame:
    """若 df 为空则附带 message 返回，否则原样返回。"""
    if df is None or df.empty:
        return _empty_df(message)
    return df


def _get_basic() -> pd.DataFrame:
    """获取全部在市股票基础信息（含 industry 字段），带缓存。"""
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


def clear_cache():
    """清空取数缓存（需要拉取最新数据时调用）。"""
    _BASIC_CACHE.clear()
    _RATIO_CACHE.clear()
    print("[finance_peer] 缓存已清空")


def _cached_ratio(ts_code: str, sleep_sec: float = 0.05) -> pd.DataFrame:
    """带缓存与节流的单家指标拉取，内部复用甲的 get_ratio_table。"""
    code = ts_code.strip().upper()
    if code in _RATIO_CACHE:
        return _RATIO_CACHE[code]
    if sleep_sec and sleep_sec > 0:
        time.sleep(sleep_sec)
    ratio = get_ratio_table(code)
    _RATIO_CACHE[code] = ratio   # 空表也缓存，避免反复重试失败代码
    return ratio


def _pick_year(panels: dict, year=None):
    """决定横向对比的年份：默认取最近完整年度（与甲 target_years 一致）。"""
    target_years = _target_years()[0]
    if year is None:
        return target_years[-1]
    year = int(year)
    if year not in target_years:
        return _empty_df(
            f"年份 {year} 不在甲模块口径范围 {target_years} 内；请传入 {target_years} 中的年份"
        )
    return year


# ============================================================================

# 二、行业名单
# ============================================================================

def get_industry_list() -> pd.DataFrame:
    """
    【对外主函数 1】行业名单。
    返回 Tushare 行业分类清单，index=行业名，列=['公司数']，按公司数降序。
    附带信息（df.attrs）：
        'total_companies' -> 在市公司总数
        'message'         -> 异常提示（正常为空字符串）
    异常返回空 DataFrame + attrs['message']。
    """
    basic = _get_basic()
    if basic.empty:
        return basic
    valid = basic[basic["industry"] != ""]
    out = (valid.groupby("industry")["ts_code"].count()
           .sort_values(ascending=False)
           .to_frame("公司数"))
    out.index.name = "行业"
    out.attrs["total_companies"] = len(basic)
    out.attrs["message"] = ""
    return out


def get_industry_members(industry: str) -> pd.DataFrame:
    """
    【对外主函数 2】某行业的上市公司名单。
    参数：
        industry  行业名，如 '白酒' / '乳制品' / '半导体'（须与 get_industry_list() 一致）
    返回：DataFrame，列 = ts_code, name, area, industry, list_date，按 ts_code 升序。
    附带信息（df.attrs）：'industry'、'count'、'message'。
    行业不存在或为空时返回空 DataFrame + attrs['message']。
    """
    if not isinstance(industry, str) or not industry.strip():
        return _empty_df("行业名为空：请传入 get_industry_list() 中的行业名称，如 '白酒'")
    industry = industry.strip()
    basic = _get_basic()
    if basic.empty:
        return basic
    if industry not in set(basic["industry"]):
        return _empty_df(f"未找到行业 '{industry}'，请先调用 get_industry_list() 查看可选行业")
    cols = ["ts_code", "name", "area", "industry", "list_date"]
    out = basic.loc[basic["industry"] == industry, cols].sort_values("ts_code").reset_index(drop=True)
    out.attrs["industry"] = industry
    out.attrs["count"] = len(out)
    out.attrs["message"] = ""
    return out


def get_company_industry(ts_code: str) -> str:
    """查询单家公司所属行业；查不到返回空字符串。"""
    if not isinstance(ts_code, str) or not ts_code.strip():
        return ""
    basic = _get_basic()
    if basic.empty:
        return ""
    hit = basic.loc[basic["ts_code"] == ts_code.strip().upper(), "industry"]
    return str(hit.iloc[0]) if len(hit) else ""


# ============================================================================

# 三、同行业各家指标（批量横向面板）
# ============================================================================

def get_peer_ratio_panel(
    industry: str,
    year=None,
    max_companies: int = 30,
    ts_codes=None,
    sleep_sec: float = 0.05,
    verbose: bool = False,
) -> pd.DataFrame:
    """
    【对外主函数 3】同行业各家指标面板（横向分析的数据底座）。
    做法：先按行业拿到公司名单，再逐家直接复用 finance_data.get_ratio_table(ts_code)
    计算单家 12 项指标，取同一年度拼成宽表（行=公司，列=名称 + 12 项指标）。

    参数：
        industry      行业名，如 '白酒'
        year          对比年份，默认最近完整年度（2021-2025 中为 2025），可指定其中任一年
        max_companies 最多拉取家数（默认 30，控制积分与耗时；行业公司更多时只取前 N 家）
        ts_codes      自定义同业代码列表（给定后忽略 industry / max_companies，便于自选可比公司）
        sleep_sec     每家之间的节流秒数（默认 0.05，避免高频请求）
        verbose       是否逐家打印进度（默认 False）

    返回：DataFrame，index=ts_code，列 = ['name'] + 12 项指标（与甲同名同口径）。
    附带信息（df.attrs）：
        'industry'  -> 行业名（自定义时为 '自定义同业'）
        'year'      -> 对比年份
        'metrics'   -> 12 项指标名列表
        'direction' -> METRIC_DIRECTION
        'failed'    -> 取数失败或全空的 ts_code 列表
        'message'   -> 异常提示（正常为空字符串）
    异常（如行业不存在、无可用公司、年份非法）返回空 DataFrame + attrs['message']。
    """
    yr = _pick_year({}, year)
    if isinstance(yr, pd.DataFrame):
        return yr
    year = int(yr)

    # 1) 确定公司名单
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

    # 2) 逐家复用甲的 get_ratio_table，取同一年度的 12 项指标
    rows, failed = {}, []
    total = len(codes)
    for i, code in enumerate(codes, 1):
        ratio = _cached_ratio(code, sleep_sec=sleep_sec)
        if verbose:
            print(f"[finance_peer] ({i}/{total}) {code} "
                  + ("OK" if not ratio.empty else "失败:" + ratio.attrs.get("message", "")))
        if ratio.empty or year not in ratio.index:
            failed.append(code)
            continue
        row = ratio.loc[year, ALL_METRICS].astype(float)
        row.name = code
        rows[code] = row

    if not rows:
        return _empty_df(
            f"{industry_label} 的 {len(codes)} 家公司均未取到 {year} 年报指标，"
            "请检查股票代码或 Tushare 积分（三大报表接口）"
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
    panel.attrs["n_requested"] = len(codes)
    panel.attrs["message"] = ""
    return panel


# ============================================================================

# 四、同业横向比较逻辑
# ============================================================================

def summarize_panel(peer_panel: pd.DataFrame) -> pd.DataFrame:
    """
    由各家指标面板计算行业描述统计（横向分布）。
    返回 DataFrame：index=12 项指标（按维度顺序），
    columns=['均值','中位数','最大值','最小值','标准差','有效样本数','方向']。
    """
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


def compare_with_industry(
    target_code: str,
    industry: str = None,
    year=None,
    peer_panel: pd.DataFrame = None,
    max_companies: int = 30,
    sleep_sec: float = 0.05,
    verbose: bool = False,
) -> pd.DataFrame:
    """
    【对外主函数 4】目标公司 vs 同行业横向对标（核心同业比较逻辑）。
    步骤：
      1) 若未传 peer_panel，则按 target_code 所属行业（或传入的 industry）批量拉同业面板；
      2) 逐项指标与行业均值 / 中位数 / 极值对比，计算优势排名与分位（考虑指标方向：
         资产负债率越低越优，其余越高越优）；
      3) 给出「优于 / 持平 / 劣于」行业中位数的判定与三大维度文字结论。

    参数：
        target_code   目标公司标准代码，如 '600519.SH'
        industry      可选，指定行业（默认按 target_code 自动查询所属行业）
        year          对比年份，默认最近完整年度（需与面板一致）
        peer_panel    可选，外部传入已构建的同业面板，避免重复拉数
        max_companies 最多对比家数（含目标公司，默认 30）
        sleep_sec     批量取数节流秒数
        verbose       是否打印进度

    返回：DataFrame，index=12 项指标（按维度顺序），列包括：
        ['维度','目标公司','行业均值','行业中位数','行业最大值','行业最小值',
         '优势排名','共N家','分位','较均值偏离','较中位数偏离','对比结论','方向']
    附带信息（df.attrs）：
        'target' / 'target_name' / 'industry' / 'year' / 'n_peers' /
        'dimension_conclusion' -> {维度: 文字结论} /
        'summary' -> 行业描述统计表 / 'message'
    目标代码非法、不在面板中或同业不足时返回空 DataFrame + attrs['message']。
    """
    if not isinstance(target_code, str) or not target_code.strip():
        return _empty_df("目标公司代码为空：请传入标准 ts_code，如 '600519.SH'")
    code = target_code.strip().upper()

    # 1) 取面板
    if peer_panel is None or peer_panel.empty:
        ind = industry or get_company_industry(code)
        if not ind:
            return _empty_df(f"未查到 {code} 的所属行业，请确认代码或手动传入 industry")
        panel = get_peer_ratio_panel(
            ind, year=year, max_companies=max_companies,
            sleep_sec=sleep_sec, verbose=verbose,
        )
    else:
        panel = peer_panel.copy()
        ind = industry or panel.attrs.get("industry", "") or get_company_industry(code)
        if year is not None and int(year) != panel.attrs.get("year"):
            return _empty_df(f"指定年份 {year} 与传入面板年份 {panel.attrs.get('year')} 不一致")

    if panel.empty:
        return panel
    if code not in panel.index:
        # 目标公司不在默认截取的前 N 家里：将其单独补入面板再比较
        solo = get_peer_ratio_panel(
            "", ts_codes=[code], year=panel.attrs.get("year"), sleep_sec=sleep_sec
        )
        if solo.empty:
            return _empty_df(f"目标公司 {code} 指标获取失败：{solo.attrs.get('message', '')}")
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
        # 优势排名：'higher' 数值大排前；'lower' 数值小排前
        score = valid if direction == "higher" else -valid
        my_score = v if direction == "higher" else -v
        ranks[m] = int((score > my_score).sum() + 1)
        # 分位：优于同业的百分比（越高越优的指标，分位越高越好）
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

    # 三大维度文字结论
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

# 五、行业均值趋势（纵向辅助，便于和甲的趋势接口对齐）
# ============================================================================

def get_industry_trend(
    industry: str,
    group_name: str,
    year=None,
    max_companies: int = 30,
    sleep_sec: float = 0.05,
    verbose: bool = False,
) -> pd.DataFrame:
    """
    【对外主函数 5】某维度的行业均值近 5 年趋势（辅助纵向对照）。
    复用甲 get_ratio_table 的 5 年指标表，对同行业公司逐年取均值。
    参数：
        industry      行业名
        group_name    '偿债能力' / '营运能力' / '盈利能力'
        year          保留兼容参数（趋势固定为近 5 年，忽略）
    返回：DataFrame，index=year，列=该维度各指标的行业均值。
    附带信息（df.attrs）：'metrics'、'direction'（行业均值趋势方向）、'group'、'message'。
    异常返回空 DataFrame + attrs['message']。
    """
    if group_name not in METRIC_GROUPS:
        return _empty_df(f"未知能力维度：'{group_name}'，可选 {list(METRIC_GROUPS.keys())}")
    members = get_industry_members(industry)
    if members.empty:
        return members
    codes = members["ts_code"].tolist()[:int(max_companies)] if max_companies else members["ts_code"].tolist()

    frames = {}
    for i, code in enumerate(codes, 1):
        ratio = _cached_ratio(code, sleep_sec=sleep_sec)
        if verbose:
            print(f"[finance_peer] 趋势 ({i}/{len(codes)}) {code} " + ("OK" if not ratio.empty else "失败"))
        if not ratio.empty:
            frames[code] = ratio[METRIC_GROUPS[group_name]]
    if not frames:
        return _empty_df(f"{industry} 未取到任何公司的指标，无法计算行业均值趋势")

    years = _target_years()[0]
    # 逐年对有效公司取均值（NaN 自动跳过）
    stacked = pd.concat(frames.values(), keys=frames.keys(), axis=0)
    mean_trend = stacked.groupby(level=1).mean().reindex(years)
    mean_trend.index.name = "year"
    mean_trend = mean_trend.replace([np.inf, -np.inf], np.nan)
    metrics = mean_trend.columns.tolist()
    mean_trend.attrs.update({
        "metrics": metrics,
        "direction": {m: _trend_direction(mean_trend[m]) for m in metrics},
        "group": group_name,
        "industry": members.attrs["industry"],
        "message": "",
    })
    return mean_trend

# ============================================================================
# 5. 丙 · 网页层（app）：页面配置、标签页、选择器、图表展示
# ============================================================================
# 页面配置与样式
# ============================================================================
st.set_page_config(
    page_title="上市公司财务分析",
    page_icon="✨",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown(
    """
    <style>
    /* ===== 淡黄 + 金色 视觉体系 ===== */
    :root {
        --gold: #d4a017;
        --gold-deep: #b8860b;
        --gold-soft: #f5c518;
        --cream-bg: #fdf9ef;
        --cream-card: #fdfaf3;
        --cream-line: #f0e8d5;
        --ink: #4a4a3a;
        --ink-muted: #a8a294;
    }

    /* 页面背景：淡黄 */
    .stApp { background: #fdf9ef; }

    /* 主容器内边距 */
    .block-container { padding-top: 1.2rem; padding-bottom: 2.5rem; max-width: 1200px; }

    /* 标题 */
    h1 { color: #4a4a3a; font-weight: 700; letter-spacing: 0.5px; }
    h2, h3, h4 { color: #5a5238; }
    h2 { font-weight: 600; }

    /* 侧边栏：淡金底 + 专属星星/圆斑装饰（与主页面风格统一） */
    [data-testid="stSidebar"] {
        position: relative;
        background: #fbf4e2;
        border-right: 1px solid #f0e8d5;
    }
    [data-testid="stSidebar"] > div { position: relative; z-index: 1; }
    [data-testid="stSidebar"]::before {
        content: "";
        position: absolute;
        inset: 0;
        pointer-events: none;
        z-index: 0;
        background-repeat: no-repeat;
        background-image:
            url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 40 40'%3E%3Cpath d='M20 2 L23 17 L38 20 L23 23 L20 38 L17 23 L2 20 L17 17 Z' fill='%23f5c518' opacity='0.72'/%3E%3C/svg%3E"),
            url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 30 30'%3E%3Cpath d='M15 2 L17 12 L27 15 L17 18 L15 28 L13 18 L3 15 L13 12 Z' fill='none' stroke='%23f2c94c' stroke-width='1.8' opacity='0.85'/%3E%3C/svg%3E"),
            url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'%3E%3Cpath d='M12 1.7 L14.9 8.6 L22.4 9.2 L16.8 14.2 L18.4 21.5 L12 17.6 L5.6 21.5 L7.2 14.2 L1.6 9.2 L9.1 8.6 Z' fill='%23f5d878' opacity='0.78'/%3E%3C/svg%3E"),
            url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 20 20'%3E%3Cpath d='M10 1 L12.2 7.8 L19 10 L12.2 12.2 L10 19 L7.8 12.2 L1 10 L7.8 7.8 Z' fill='%23ffe08a' opacity='0.9'/%3E%3C/svg%3E"),
            url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 44 44'%3E%3Cg stroke='%23f2c94c' stroke-width='2' stroke-linecap='round' opacity='0.75'%3E%3Cpath d='M22 6 V2 M22 38 V42 M6 22 H2 M38 22 H42 M10 10 L7 7 M34 34 L37 37 M34 10 L37 7 M10 34 L7 37'/%3E%3C/g%3E%3Ccircle cx='22' cy='22' r='5' fill='%23f5c518' opacity='0.85'/%3E%3C/svg%3E"),
            radial-gradient(circle at 94% 6%, rgba(255,233,168,0.65) 0 88px, transparent 90px),
            radial-gradient(circle at 8% 80%, rgba(255,238,190,0.55) 0 105px, transparent 107px),
            radial-gradient(circle at 88% 56%, rgba(255,244,210,0.5) 0 58px, transparent 60px);
        background-size:
            30px 30px, 26px 26px, 22px 22px, 16px 16px, 32px 32px,
            auto, auto, auto;
        background-position:
            top 95px right 16px,
            top 60% left 16px,
            bottom 140px right 20px,
            bottom 50px left 24px,
            bottom 210px right 18px,
            top left, top left, top left;
    }

    /* 侧边栏收起/展开按钮：金色立体圆形按钮（kind 属性兜底，覆盖所有状态） */
    button[data-testid="stBaseButton-headerNoPadding"],
    button[data-testid="stBaseButton-header"],
    button[kind="header"],
    button[kind="headerNoPadding"],
    [data-testid="collapsedControl"] {
        width: 38px !important; height: 38px !important; min-width: 38px !important; min-height: 38px !important;
        border-radius: 50% !important;
        background: linear-gradient(145deg, #ffe9a8, #f5d878) !important;
        border: 1px solid #f2d98a !important;
        box-shadow: 0 4px 10px rgba(200,150,30,0.32), inset 0 -3px 0 rgba(190,130,20,0.35), inset 0 2px 0 rgba(255,255,255,0.5);
        color: #8a6d1f !important;
    }
    button[data-testid="stBaseButton-headerNoPadding"] svg,
    button[data-testid="stBaseButton-header"] svg,
    button[kind="header"] svg,
    button[kind="headerNoPadding"] svg,
    [data-testid="collapsedControl"] svg {
        fill: #8a6d1f !important;
        stroke: #8a6d1f !important;
        width: 20px; height: 20px;
    }
    button[data-testid="stBaseButton-headerNoPadding"]:hover,
    button[data-testid="stBaseButton-header"]:hover,
    button[kind="header"]:hover,
    button[kind="headerNoPadding"]:hover,
    [data-testid="collapsedControl"]:hover {
        background: linear-gradient(145deg, #fff2c6, #f7e0a0) !important;
        transform: translateY(1px);
    }

    /* 顶部 header 条：透明压缩，消除标题上方的空白带 */
    [data-testid="stHeader"], [data-testid="stHeader"] > div {
        background: transparent !important;
        height: 2.4rem; min-height: 2.4rem;
    }
    [data-testid="stHeader"] { visibility: visible; }
    [data-testid="stAppViewContainer"] { margin-top: 0; }

    /* 指标卡片：白底 + 圆角 + 微立体 */
    [data-testid="stMetric"] {
        background: #ffffff;
        border: 1px solid #f0e8d5;
        border-radius: 14px;
        padding: 14px 16px;
        box-shadow: 0 3px 9px rgba(120,100,40,0.08), inset 0 -3px 0 rgba(230,210,160,0.4);
    }
    [data-testid="stMetricValue"] { color: #d4a017; font-weight: 600; }
    [data-testid="stMetricLabel"] { color: #a8a294; }

    /* 标签页：胶囊按钮化（立体按压感） */
    .stTabs [data-baseweb="tab-list"] { gap: 10px; }
    .stTabs [data-baseweb="tab"] {
        border-radius: 999px;
        padding: 8px 22px;
        background: #ffffff;
        border: 1px solid #f0e8d5;
        color: #8a8a7a;
        box-shadow: 0 2px 5px rgba(120,100,40,0.06);
    }
    .stTabs [aria-selected="true"] {
        background: linear-gradient(145deg, #ffe9a8, #f5d878) !important;
        color: #8a6d1f !important;
        box-shadow: 0 4px 10px rgba(200,150,30,0.32), inset 0 -3px 0 rgba(190,130,20,0.35), inset 0 2px 0 rgba(255,255,255,0.5);
        border: 1px solid #f2d98a !important;
    }

    /* 单选（胶囊 + 立体，选中为金色胶囊） */
    .stRadio [role="radiogroup"] {
        gap: 6px;
    }
    .stRadio [role="radiogroup"] label {
        border-radius: 999px !important;
        padding: 6px 16px !important;
        background: #ffffff;
        border: 1px solid #f0e8d5;
        box-shadow: 0 2px 5px rgba(120,100,40,0.06);
        transition: all 0.15s ease;
    }
    .stRadio [role="radiogroup"] label:has(input:checked) {
        background: linear-gradient(145deg, #ffe9a8, #f5d878) !important;
        border: 1px solid #f2d98a !important;
        box-shadow: 0 4px 10px rgba(200,150,30,0.32), inset 0 -3px 0 rgba(190,130,20,0.35), inset 0 2px 0 rgba(255,255,255,0.5);
    }
    .stRadio [role="radiogroup"] label:has(input:checked) div { color: #8a6d1f !important; font-weight: 600; }

    /* 按钮：立体按压式（高光 + 底边 + 投影） */
    .stButton button {
        border-radius: 999px !important;
        background: linear-gradient(145deg, #ffe9a8, #f5d878) !important;
        color: #8a6d1f !important;
        border: 1px solid #f2d98a !important;
        box-shadow: 0 4px 10px rgba(200,150,30,0.32), inset 0 -3px 0 rgba(190,130,20,0.35), inset 0 2px 0 rgba(255,255,255,0.5);
        font-weight: 600;
    }
    .stButton button:hover {
        background: linear-gradient(145deg, #fff2c6, #f7e0a0) !important;
        color: #6b5209 !important;
        box-shadow: 0 2px 6px rgba(200,150,30,0.3), inset 0 -2px 0 rgba(190,130,20,0.35), inset 0 2px 0 rgba(255,255,255,0.5);
        transform: translateY(1px);
    }
    .stButton button:active {
        transform: translateY(2px);
        box-shadow: 0 1px 3px rgba(200,150,30,0.3), inset 0 -1px 0 rgba(190,130,20,0.35);
    }

    /* 输入框 / 下拉框：胶囊圆角 */
    [data-baseweb="input"], [data-baseweb="select"] > div {
        border-radius: 999px !important;
        background: #fdfaf3 !important;
        border-color: #f0e8d5 !important;
    }
    .stTextInput input { border-radius: 999px !important; background: #fdfaf3 !important; }

    /* 提示框配色 */
    .stInfo { background: #fdf6e3; border-left: 4px solid #f5c518; border-radius: 10px; }
    .stWarning { background: #fdf3e0; border-left: 4px solid #e6a800; border-radius: 10px; }

    /* 展开器 */
    .stExpander { border: 1px solid #f0e8d5; border-radius: 12px; background: #ffffff; }

    /* 表格 */
    [data-testid="stDataFrame"] { border: 1px solid #f0e8d5; border-radius: 12px; }

    /* 筛选条件卡片（双栏布局外框） */
    [data-testid="stVerticalBlockBorderWrapper"] {
        background: #ffffff;
        border: 1px solid #f0e8d5;
        border-radius: 16px;
        box-shadow: 0 3px 9px rgba(120,100,40,0.08), inset 0 -3px 0 rgba(230,210,160,0.4);
        padding: 10px 16px 6px 16px;
    }
    .filter-label { font-size: 13px; font-weight: 600; color: #5a5238; margin: 0 0 6px 0 !important; }

    /* 筛选卡片左栏（维度选择）整体下移，使其与右栏在方框中垂直居中 */
    [data-testid="stVerticalBlockBorderWrapper"] [data-testid="stHorizontalBlock"] [data-testid="stColumn"]:first-child > div {
        padding-top: 30px;
    }
    /* info 提示框统一成淡黄风格（去掉默认蓝色） */
    [data-testid="stAlert"] {
        background-color: #fffaf0 !important;
        border: 1px solid #f5e6c8 !important;
        border-left: 3px solid #f5d878 !important;
        color: #8a6d1f !important;
    }
    [data-testid="stAlert"] [data-testid="stMarkdownContainer"] p,
    [data-testid="stAlert"] p { color: #8a6d1f !important; }

    /* 目标公司高亮 */
    .hl-target { color: #c0392b; font-weight: 700; }
    .small-note { color: #a8a294; font-size: 0.86rem; }
    </style>
    """,
    unsafe_allow_html=True,
)

# 背景散落的金色星星装饰（多种手绘闪光元素）+ 淡金色块丰富背景
st.markdown(
    """
    <div class="bg-blobs" aria-hidden="true">
      <div class="blob blob-1"></div>
      <div class="blob blob-2"></div>
      <div class="blob blob-3"></div>
    </div>
    <div class="star-deco" aria-hidden="true">
        <svg class="star-1" viewBox="0 0 40 40" width="40" height="40"><path d="M20 2 L23 17 L38 20 L23 23 L20 38 L17 23 L2 20 L17 17 Z" fill="#f5c518" opacity="0.75"/></svg>
        <svg class="star-2" viewBox="0 0 24 24" width="24" height="24"><path d="M12 1 L14 9 L22 12 L14 15 L12 23 L10 15 L2 12 L10 9 Z" fill="#ffe08a"/></svg>
        <svg class="star-3" viewBox="0 0 30 30" width="30" height="30"><path d="M15 2 L17 12 L27 15 L17 18 L15 28 L13 18 L3 15 L13 12 Z" fill="none" stroke="#f2c94c" stroke-width="1.8"/></svg>
        <svg class="star-4" viewBox="0 0 20 20" width="20" height="20"><path d="M10 1 L12.2 7.8 L19 10 L12.2 12.2 L10 19 L7.8 12.2 L1 10 L7.8 7.8 Z" fill="#ffe9a8"/></svg>
        <svg class="star-5" viewBox="0 0 24 24" width="24" height="24"><path d="M12 1.7 L14.9 8.6 L22.4 9.2 L16.8 14.2 L18.4 21.5 L12 17.6 L5.6 21.5 L7.2 14.2 L1.6 9.2 L9.1 8.6 Z" fill="#f5c518" opacity="0.8"/></svg>
        <svg class="star-6" viewBox="0 0 24 24" width="24" height="24"><path d="M12 2 L13.8 8.2 L20 10 L13.8 11.8 L12 18 L10.2 11.8 L4 10 L10.2 8.2 Z" fill="none" stroke="#f2c94c" stroke-width="1.6"/></svg>
        <svg class="star-7" viewBox="0 0 36 36" width="36" height="36"><path d="M18 4 L19.6 14 L28 18 L19.6 22 L18 32 L16.4 22 L8 18 L16.4 14 Z" fill="#f5d878" opacity="0.65"/></svg>
        <svg class="star-8" viewBox="0 0 26 26" width="26" height="26"><path d="M13 1 L14.4 8.6 L22 13 L14.4 17.4 L13 25 L11.6 17.4 L4 13 L11.6 8.6 Z" fill="#ffe9a8" opacity="0.85"/></svg>
        <svg class="star-9" viewBox="0 0 44 44" width="44" height="44"><g stroke="#f2c94c" stroke-width="2" stroke-linecap="round" opacity="0.8"><path d="M22 6 V2 M22 38 V42 M6 22 H2 M38 22 H42 M10 10 L7 7 M34 34 L37 37 M34 10 L37 7 M10 34 L7 37"/></g><circle cx="22" cy="22" r="5" fill="#f5c518" opacity="0.85"/></svg>
        <svg class="star-10" viewBox="0 0 30 30" width="30" height="30"><path d="M15 3 L16.2 10.8 L24 15 L16.2 19.2 L15 27 L13.8 19.2 L6 15 L13.8 10.8 Z" fill="#ffd76e" opacity="0.7"/></svg>
        <svg class="star-11" viewBox="0 0 26 26" width="26" height="26"><path d="M13 1.5 L16 8.5 L23.5 13 L16 17.5 L13 24.5 L10 17.5 L2.5 13 L10 8.5 Z" fill="none" stroke="#e8b93a" stroke-width="1.6" opacity="0.7"/></svg>
        <svg class="star-12" viewBox="0 0 20 20" width="20" height="20"><path d="M10 2 L11.3 8.7 L18 10 L11.3 11.3 L10 18 L8.7 11.3 L2 10 L8.7 8.7 Z" fill="#f5c518" opacity="0.6"/></svg>
    </div>
    <style>
    /* 淡金色背景圆斑，丰富背景层次 */
    .bg-blobs { position: fixed; top: 0; left: 0; width: 100%; height: 100%; pointer-events: none; z-index: 0; }
    .blob { position: absolute; border-radius: 50%; }
    .blob-1 { top: -80px; right: -80px; width: 280px; height: 280px; background: #fff2cd; opacity: 0.55; }
    .blob-2 { bottom: -60px; left: -60px; width: 220px; height: 220px; background: #fdefc4; opacity: 0.5; }
    .blob-3 { top: 40%; left: 30%; width: 160px; height: 160px; background: #fff7e0; opacity: 0.4; }

    .star-deco { position: fixed; top: 0; left: 0; width: 100%; height: 100%; pointer-events: none; z-index: 0; }
    .star-deco svg { position: absolute; }
    .star-1 { top: 90px; right: 8%; }
    .star-2 { top: 30px; right: 24%; }
    .star-3 { bottom: 120px; left: 4%; }
    .star-4 { top: 45%; right: 4%; }
    .star-5 { top: 18%; left: 45%; }
    .star-6 { bottom: 40px; right: 30%; }
    .star-7 { top: 12%; right: 40%; }
    .star-8 { bottom: 30%; left: 12%; }
    .star-9 { top: 65%; right: 18%; }
    .star-10 { top: 8%; left: 6%; }
    .star-11 { bottom: 8%; left: 38%; }
    .star-12 { top: 55%; right: 42%; }
    </style>
    """,
    unsafe_allow_html=True,
)

# 指标格式化辅助：比率/百分比类指标以 % 展示，其余保留小数
PCT_METRICS = {"资产负债率", "ROE", "销售净利率", "总资产收益率", "毛利率", "营业利润率"}
GROUPS = list(METRIC_GROUPS.keys())
ALL_METRICS = [m for g in GROUPS for m in METRIC_GROUPS[g]]


def fmt_val(v, metric, digits=2):
    if v is None or (isinstance(v, float) and (np.isnan(v) or np.isinf(v))):
        return "—"
    if pd.isna(v):
        return "—"
    return f"{v * 100:.{digits}f}%" if metric in PCT_METRICS else f"{v:.{digits}f}"


def metric_direction_note(metric, direction, span_label="所选区间"):
    """结合指标方向（资产负债率越低越优）给出「变好/变差」判断。"""
    lower_better = METRIC_DIRECTION.get(metric, "higher") == "lower"
    if direction in ("上升", "下降"):
        good = (direction == "下降") if lower_better else (direction == "上升")
        return f"{span_label}{direction}，{'整体变好' if good else '整体变差'}"
    if direction == "平稳":
        return f"{span_label}基本平稳"
    if direction == "波动":
        return f"{span_label}区间波动，无明显单向趋势"
    return "数据不足，无法判断趋势"


# ============================================================================
# 缓存取数层（避免反复调用 Tushare 消耗积分）
# 返回 (DataFrame, attrs_dict)，确保 attrs 经 cache_data 序列化后不丢失
# ============================================================================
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
    """自适应上限：小行业全取，大行业封顶，兼顾统计完整性与耗时/积分。"""
    if n_members <= 30:
        return n_members
    if n_members <= 80:
        return 40
    return 50


# ============================================================================
# 侧边栏：全局输入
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

st.markdown(
    """
    <div class="app-logo-row">
      <div class="app-logo-badge">
        <svg width="26" height="26" viewBox="0 0 26 26">
          <path d="M13 2 L15 10 L23 13 L15 16 L13 24 L11 16 L3 13 L11 10 Z" fill="#b8860b"/>
          <path d="M20 3 L20.8 6 L24 7 L20.8 8 L20 11 L19.2 8 L16 7 L19.2 6 Z" fill="#d4a017"/>
        </svg>
      </div>
      <h1 class="app-logo-title">上市公司财务分析</h1>
    </div>
    <style>
    .app-logo-row { display: flex; align-items: center; gap: 14px; margin-bottom: 1.4rem; }
    .app-logo-badge {
      width: 46px; height: 46px; border-radius: 14px;
      background: linear-gradient(145deg, #ffe9a8, #f5d878);
      box-shadow: 0 4px 10px rgba(180,140,40,0.22), inset 0 -3px 0 rgba(200,150,30,0.25), inset 0 2px 0 rgba(255,255,255,0.55);
      display: flex; align-items: center; justify-content: center;
      flex-shrink: 0;
    }
    .app-logo-title { margin: 0 !important; padding: 0 !important; }
    </style>
    """,
    unsafe_allow_html=True,
)

tab_trend, tab_peer = st.tabs([
    "📈 财务趋势分析",
    "🏷️ 财务同业比较",
])


# ============================================================================
# 标签页 1：财务趋势分析（甲）
# ============================================================================
with tab_trend:
    st.subheader("财务趋势分析 · 单家公司财务趋势")
    # ---- 筛选卡片：左「选择能力维度」，右「选择年份或年份区间」（参考设计稿双栏排版）----
    with st.container(border=True):
        c_left, c_right = st.columns([1, 1.45])
        with c_left:
            st.markdown('<p class="filter-label">选择能力维度</p>', unsafe_allow_html=True)
            group_t = st.radio("选择能力维度", GROUPS, horizontal=True,
                               key="trend_group", label_visibility="collapsed")
        with c_right:
            st.markdown('<p class="filter-label">选择年份或年份区间</p>', unsafe_allow_html=True)
            year_mode = st.radio(
                "分析方式", ["默认（近 5 年）", "自定义年份 / 区间"],
                horizontal=True, key="trend_year_mode", label_visibility="collapsed",
            )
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

        # 1) 先展示最新一期（区间内最后一年）指标数字
        st.markdown(f"#### 最新一期（{max(years)} 年）{group_t}指标")
        latest = ratio.loc[max(years), METRIC_GROUPS[group_t]]
        cards = st.columns(min(len(latest), 4))
        for i, (m, v) in enumerate(latest.items()):
            with cards[i % len(cards)]:
                st.metric(label=m, value=fmt_val(v, m))

        # 2) 每个指标按所选年份区间折线图（合并成一张多子图）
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
        # 淡金系调色板（多子图折线，视觉统一）
        palette = ["#d4a017", "#e0a82c", "#c9902a", "#b8860b",
                   "#f0b429", "#a67c00", "#d9a520", "#caa027"]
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

        # 3) 看这家公司在所选区间内是变好还是变差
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
# 标签页 2：财务同业比较（乙）
# ============================================================================
with tab_peer:
    st.subheader("财务同业比较分析 · 同行业多家公司")

    # 行业下拉框：默认跟随输入公司所属行业，可手动改选
    inds, inds_attrs = cached_industry_list()
    if inds.empty:
        st.warning(inds_attrs.get("message", "行业名单加载失败"))
    else:
        ind_options = inds.index.tolist()
        default_ind = cached_company_industry(ts_code)
        if default_ind not in ind_options:
            default_ind = ind_options[0]
        # 侧边栏公司变化时，主动让行业下拉框跟随新公司所属行业。
        # 带 key 的 selectbox 一旦有 session_state 值，index 参数会被忽略，故需手动重置。
        if st.session_state.get("_peer_last_ts_code") != ts_code:
            st.session_state["_peer_last_ts_code"] = ts_code
            st.session_state["peer_industry"] = default_ind
        industry = st.selectbox(
            "选择行业（默认跟随输入公司）", ind_options,
            index=ind_options.index(default_ind), key="peer_industry",
        )
        members = get_industry_members(industry)
        n_members = len(members)
        cap = adaptive_cap(n_members)
        st.caption(
            f"「{industry}」行业共 **{n_members}** 家在市公司，"
            f"按自适应上限取 **{min(cap, n_members)}** 家做全量统计；"
            "图表精选 Top N 并高亮目标公司。"
        )

        group_p = st.radio("选择能力维度", GROUPS, horizontal=True, key="peer_group")
        metric_p = st.selectbox(
            "选择要横向对比的指标", METRIC_GROUPS[group_p], key="peer_metric"
        )
        # 对比年份：不额外增加取数成本，默认最近完整年度
        target_years = _target_years()[0]
        year_p = st.selectbox("对比年份", target_years[::-1], index=0, key="peer_year")

        panel, panel_attrs = cached_peer_panel(industry, int(year_p), cap)
        if panel.empty:
            st.warning(panel_attrs.get("message", "同业数据获取失败"))
        else:
            # ---- 横向柱状图：统计全量 + 图表精选 Top N，目标公司高亮 ----
            valid = panel[["name", metric_p]].copy()
            valid[metric_p] = pd.to_numeric(valid[metric_p], errors="coerce")
            valid = valid.dropna(subset=[metric_p]).sort_values(metric_p, ascending=False)
            top_options = {"Top 5": 5, "Top 7": 7, "Top 10": 10, "全部": len(valid)}
            top_choice = st.radio("图表展示家数", list(top_options.keys()), horizontal=True, index=1)
            k = top_options[top_choice]
            show_df = valid.head(k).copy()
            # 目标公司若不在 Top k 中，补进图表以便高亮对比
            target_in = ts_code in show_df.index
            if not target_in and ts_code in valid.index:
                show_df = pd.concat([show_df, valid.loc[[ts_code]]])
            show_df = show_df.reset_index()

            median_v = float(valid[metric_p].median())
            mean_v = float(valid[metric_p].mean())
            colors = ["#c0392b" if c == ts_code else "#e0b84c" for c in show_df["ts_code"]]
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

            # ---- 目标公司 vs 同业全量对标表（来自乙 compare_with_industry）----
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