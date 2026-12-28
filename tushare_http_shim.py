# -*- coding: utf-8 -*-
"""
tushare_http_shim —— 网页层(丙)的运行环境适配，不属于甲乙数据层。

当本机未安装 tushare 包时，向 sys.modules 注入一个轻量兼容对象，
直接以 HTTP POST 调用 Tushare Pro 官方接口(http://api.tushare.pro)，
提供与 tushare.pro_api(token) 相同的方法签名：
    pro.balancesheet(ts_code=..., period=...)  -> DataFrame
    pro.income(...) / pro.cashflow(...) / pro.stock_basic(...)
这样甲(finance_data.py)、乙(finance_peer.py) 无需改动一行代码即可运行。

若本机已安装官方 tushare，则本模块不做任何替换，优先使用官方库。
"""
import sys
import types
import time
import requests
import pandas as pd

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