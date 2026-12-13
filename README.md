# phd-openings · 数据管线

全球 PhD 岗位聚合页的数据来源。网页本体托管在豆包，这个仓库只做三件事：
抓取、存 JSON、让网页能跨域读到。

## 数据地址

```
https://raw.githubusercontent.com/epiphany-sys/phd-openings/main/positions.json
```

- `raw.githubusercontent.com` 返回 `Access-Control-Allow-Origin: *`，静态页可以直接 `fetch`。
- 边缘缓存约 5 分钟，提交后几分钟内即可读到新数据。
- 页面每次加载、以及每 30 分钟（页面可见时）带 `?t=<毫秒>` 绕过缓存重拉一次。

## 抓取

`crawler/fetch_positions.py`，依赖 `requests` / `beautifulsoup4` / `feedparser`。

```bash
pip install requests beautifulsoup4 feedparser
python crawler/fetch_positions.py --out positions.json --debug
```

当前可抓：ETH Zurich（`jobs.ethz.ch`）、jobs.ac.uk。抓不到的站点与原因见脚本里的
`KNOWN_DEAD`——不是配置问题，是对方站点反爬或改版，需要逐站写专用解析器。

## 自动化

`.github/workflows/update-positions.yml`：每小时第 17 分抓一次，有变化才提交。
首次推送或手动 `workflow_dispatch` 也会触发。

不需要任何密钥，也不需要本地机器开机——这是相对「本机计划任务」的关键差别。
