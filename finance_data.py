# -*- coding: utf-8 -*-
"""
finance_data.py —— 财务分析数据层（甲负责）

职责边界（与组员对齐）：
    本模块只负责「单家公司 + 趋势」这条线：
      - 连接 Tushare、取数、清洗、算指标、定好表格式；
      - 写趋势分析逻辑（含趋势方向标记，可选加分）。
    不写任何 Streamlit 界面组件（输入框/下拉框/选择器等归丙），
    不做同业比较逻辑（行业名单、各家指标、同业比较归乙）。

对外只暴露 3 个主函数（丙、乙、丁统一按此调用）：
    get_raw_fin(ts_code)                     -> 原始财报数据
    get_ratio_table(ts_code)                 -> 指标表（固定格式：宽表，index=year）
    get_trend_by_group(ts_code, group_name)  -> 某能力维度的近 5 年趋势数据

异常约定：
    任何异常（代码不存在 / 接口返回空 / 积分不足 / 网络超时）都不会让程序崩溃，
    而是返回「空 DataFrame」，并把清晰提示写在 df.attrs['message'] 里，同时打印提示。
    调用方只需判断 df.empty 即可安全分支。

统一输入：
    ts_code：标准 Tushare 代码，如 '600887.SH' / '600519.SH'（与组员统一格式）
    范围：只取年报（end_date 以 1231 结尾），最近 5 个完整年度，按年份升序
    计算平均余额指标时，额外多取前 1 年年报作为期初，不进入最终 5 年表

数据来源：
    直接拉取三大报表（balancesheet / income / cashflow）原始科目自行计算，
    口径可控、公式可注释，方便丁拿样本公司逐项核对。
    原始表保留英文规范列名，中文字段对照见桌面「重命名.xlsx」。
"""

from __future__ import annotations

import os
import warnings
import datetime as _dt
import numpy as np
import pandas as pd

try:
    import tushare as ts
except ImportError:  # 允许在无 tushare 环境下 import 本模块做文档/测试
    ts = None

try:
    import config
except ImportError:
    config = None


# ============================================================================

import os
# 内置 token（免配置 Secrets，上传即可运行）
TUSHARE_TOKEN = "334411a809f158efe5aa7114b693a14cdf0ee1e90dcf3d3d98c3858a"
os.environ["TUSHARE_TOKEN"] = TUSHARE_TOKEN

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
    """读取 token：环境变量 > config.py，不硬编码在业务代码里。"""
    token = os.environ.get("TUSHARE_TOKEN", "")
    if not token and config is not None:
        token = getattr(config, "TOKEN", "") or getattr(config, "TUSHARE_TOKEN", "")
    return token


def _init_pro():
    """初始化 Tushare pro 接口；返回 (pro, error_msg)。"""
    token = _get_token()
    if not token:
        return None, "未找到 Tushare token：请设置环境变量 TUSHARE_TOKEN 或在 config.py 中配置"
    if ts is None:
        return None, "未安装 tushare：请执行 pip install tushare"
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