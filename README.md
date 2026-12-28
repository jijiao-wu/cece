# 上市公司财务分析网页

基于 Streamlit 的上市公司财务分析工具，输入 A 股股票代码即可查看财务趋势与同业比较。

## 功能

1. **财务趋势分析**：支持自选年份 / 年份区间（如 `2020-2023`），展示 12 项财务指标的变化趋势图与文字结论。
2. **财务同业比较**：按公司所属行业动态取同业，目标公司高亮对比。

## 本地运行

```bash
pip install -r requirements.txt -i https://mirrors.aliyun.com/pypi/simple/
streamlit run app.py
```

## 数据来源

财务数据来自 [Tushare Pro](https://tushare.pro)，需要配置 token。

## 配置 Tushare Token

- **本地运行**：在项目根目录创建 `.streamlit/secrets.toml`，内容：

  ```toml
  TUSHARE_TOKEN = "你的token"
  ```

- **Streamlit Cloud 部署**：在应用设置 → Secrets 中添加同名键 `TUSHARE_TOKEN`。

> 注意：`config.py` 与 `.streamlit/secrets.toml` 含密钥，已被 `.gitignore` 排除，请勿提交到公开仓库。
