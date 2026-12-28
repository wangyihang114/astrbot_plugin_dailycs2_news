# astrbot_plugin_dailycs2_news

给 AstrBot 用的「免 API key 联网 + 每日 CS 资讯」插件：

- `/搜 关键词`：Bing RSS 搜索，结果本地拼好直接回复，**不经过模型，0 token**。
- `/网页 网址`：抓网页正文前 1500 字，同样不走模型。
- `/资讯`：看今天的 CS 资讯。资讯默认来自 B 站 UP 主「每日CS2」当天的视频：
  优先取 B 站官方字幕，没有字幕就截帧 + Windows OCR 读底部烧录字幕，再用 DeepSeek
  总结成 2~6 条资讯条目（带 40~90 字摘要）。抓不到时回退 esportsinsider / esports.net 的 RSS。
- `/资讯 2026-12-25`、`/资讯 昨天`、`/资讯 3天前`：查指定那天的每日CS2 视频总结。
- `/资讯 刷新`：立刻重抓今天的。
- `/资讯 推送`：把当前资讯立即推送到已配置的会话。
- `/资讯 目标`：看每天同步时间与推送目标。
- 每天定时（默认 12:00）自动抓取一次并可选推送到群/私聊；当天视频还没出时会每 30
  分钟重试，最多到 21:00。

## 环境要求

| 依赖 | 说明 |
| --- | --- |
| AstrBot | v3.5 及以上（v4.x 可用） |
| Windows 10/11 | `dailycs2` 的 OCR 用 `Windows.Media.Ocr`；系统需安装 `zh-Hans-CN` 语言/OCR 包 |
| ffmpeg | 截帧用；装好放 PATH，或在配置里填 `ffmpeg_path` |
| Pillow | 拼图裁剪用，AstrBot 自带 |
| DeepSeek API key | 总结视频文案用；填 `summary_api_key`，留空会从 AstrBot 的供应商配置里找 key |

非 Windows 环境下 `/搜`、`/网页` 仍可用，`/资讯` 会自动回退到 RSS。

## 安装

1. 在 AstrBot 插件市场搜索 **QQ机器人每日CS2资讯**，或直接填仓库地址安装：

   ```text
   https://github.com/wangyihang114/astrbot_plugin_dailycs2_news
   ```

2. 或在 AstrBot 的 `data/plugins/` 下克隆本仓库后重载插件。

## 配置

在 AstrBot 仪表盘 → 插件 → QQ机器人每日CS2资讯 → 配置 中修改（对应 `_conf_schema.json`）：

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `news_sync_hour` / `news_sync_minute` | `12` / `0` | 每天几点同步 CS 资讯 |
| `news_items` | `10` | 一次保留多少条资讯 |
| `news_push_targets` | `""` | 推送目标，逗号分隔：`g:群号` 或 `f:QQ号` |
| `dailycs2_enabled` | `true` | 用每日CS2 视频文案总结；关掉则直接走 RSS |
| `dailycs2_mid` | `494669258` | UP 主 mid（每日CS2） |
| `dailycs2_max_videos` | `1` | 一天最多处理几条当天视频 |
| `dailycs2_fallback_hours` | `30` | 当天还没发视频时，用最近多少小时内的视频兜底（0=不兜底） |
| `summary_model` | `deepseek-flash` | 总结用模型 |
| `summary_api_base` | `https://api.deepseek.com/v1` | 总结用 API 地址 |
| `summary_api_key` | `""` | 留空则自动从 AstrBot 供应商配置里找 key |
| `ffmpeg_path` | `""` | ffmpeg 路径，留空自动找 |
| `ocr_ps_path` | `""` | OCR 用的 PowerShell 脚本路径，留空用插件目录里的 `ocr_win.ps1` |
| `bili_cookie` | `""` | B 站 Cookie（可选）；留空会尝试读取 `astrbot_plugin_bilibili_ai_bot` 插件的配置 |

## 工作原理

1. 用 B 站 WBI 签名接口查 UP 主「每日CS2」最近的投稿，挑出当天的视频。
2. `player/wbi/v2` 查官方字幕；没有字幕就下载低清视频（`qn=32`），用 ffmpeg 每秒截一帧，
   裁出底部字幕区域，把连续相同的帧去重后拼页，一次 PowerShell 调 Windows OCR 识别。
3. 把识别出的字幕（允许有错字，模型按 CS2 常识还原）交给 DeepSeek 整理成 JSON 资讯条目。
4. 落盘到 `plugin_data/astrbot_plugin_dailycs2_news/cs_news.json`（指定日期的历史存到
   `news_history/<日期>.json`），`/资讯` 直接渲染本地内容，不重复消耗模型 token。

## 注意

- `/搜`、`/网页` 不经过模型，本插件自身不产生 token 消耗（`/资讯` 的总结会调用一次
  DeepSeek，约几千 token）。
- 抓 B 站视频文案依赖 Cookie，登录态过期时请在配置里更新 `bili_cookie`。
- 请遵守 B 站使用条款，控制抓取频率，不要用于商业用途或批量搬运。

## License

MIT
