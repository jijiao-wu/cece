# -*- coding: utf-8 -*-
"""
finance_peer.py —— 同业比较数据层（乙负责）

职责边界（与组员对齐）：
    本模块负责「行业名单 + 各家指标 + 同业比较（横向分析）」这条线：
      - 用 Tushare stock_basic 建立行业名单，按行业筛出同行业上市公司；
      - 直接 import finance_data（甲）复用 get_ratio_table 计算单家公司 12 项指标，
        再逐家批量拉取同行业公司，汇总成「同一时点、多家公司横向对比」的指标面板；
      - 计算行业均值 / 中位数 / 极值 / 排名 / 分位 / 相对偏离，
        给出目标公司与同业的横向对标结论（含三大维度文字结论）。
    不写任何 Streamlit 界面组件（归丙），不改动甲的指标口径（归甲、丁核对）。

对外主函数（5 个，丙可直接按此调用）：
    get_industry_list()                              -> 行业名单（含公司数）
    get_industry_members(industry)                   -> 某行业上市公司名单
    get_peer_ratio_panel(industry, ...)              -> 同行业各家指标面板（横向宽表）
    compare_with_industry(target_code, ...)          -> 目标公司 vs 同业对标表
    get_industry_trend(industry, group_name, ...)    -> 行业均值近 5 年趋势（纵向辅助）

辅助函数：
    get_company_industry(ts_code)                    -> 查询单家公司所属行业
    summarize_panel(peer_panel)                      -> 由面板直接算行业描述统计
    clear_cache()                                    -> 清空取数缓存

异常约定（与甲保持一致）：
    任何异常（代码不存在 / 行业不存在 / 接口返回空 / 积分不足 / 网络超时）都不中断程序，
    返回「空 DataFrame」，并把清晰提示写在 df.attrs['message'] 里，同时打印提示。
    调用方只需判断 df.empty 即可安全分支。

数据来源：
    行业名单：pro.stock_basic(list_status='L') 的 industry 字段（Tushare 行业分类）；
    单家指标：finance_data.get_ratio_table(ts_code)，口径与甲完全一致（12 项指标，2021-2025）。
"""

from __future__ import annotations

import os
import time
import warnings
import numpy as np
import pandas as pd

import finance_data as fd

try:
    import tushare as ts
except ImportError:
    ts = None

# 云端部署：token 由 app.py 从 Secrets 注入环境变量，与甲模块保持同一套配置，不硬编码
TUSHARE_TOKEN = os.environ.get("TUSHARE_TOKEN", "")

# 复用甲的指标清单与公式（口径唯一来源，避免乙另起炉灶）
METRIC_GROUPS = fd.METRIC_GROUPS
METRIC_FORMULAS = fd.METRIC_FORMULAS
ALL_METRICS = [m for group in METRIC_GROUPS.values() for m in group]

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

def _empty_df(message: str = "") -> pd.DataFrame:
    """返回带提示信息的空 DataFrame（异常统一出口，与甲一致）。"""
    df = pd.DataFrame()
    df.attrs["message"] = message
    if message:
        print("[finance_peer] " + message)
    return df


def _msg_or_empty(df: pd.DataFrame, message: str) -> pd.DataFrame:
    """若 df 为空则附带 message 返回，否则原样返回。"""
    if df is None or df.empty:
        return _empty_df(message)
    return df


def _init_pro():
    """复用甲的连接初始化，返回 (pro, error_msg)。"""
    return fd._init_pro()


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
    ratio = fd.get_ratio_table(code)
    _RATIO_CACHE[code] = ratio   # 空表也缓存，避免反复重试失败代码
    return ratio


def _pick_year(panels: dict, year=None):
    """决定横向对比的年份：默认取最近完整年度（与甲 target_years 一致）。"""
    target_years = fd._target_years()[0]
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
            frames[code] = ratio[fd.METRIC_GROUPS[group_name]]
    if not frames:
        return _empty_df(f"{industry} 未取到任何公司的指标，无法计算行业均值趋势")

    years = fd._target_years()[0]
    # 逐年对有效公司取均值（NaN 自动跳过）
    stacked = pd.concat(frames.values(), keys=frames.keys(), axis=0)
    mean_trend = stacked.groupby(level=1).mean().reindex(years)
    mean_trend.index.name = "year"
    mean_trend = mean_trend.replace([np.inf, -np.inf], np.nan)
    metrics = mean_trend.columns.tolist()
    mean_trend.attrs.update({
        "metrics": metrics,
        "direction": {m: fd._trend_direction(mean_trend[m]) for m in metrics},
        "group": group_name,
        "industry": members.attrs["industry"],
        "message": "",
    })
    return mean_trend