# 更新日志

## v1.1.2

- 安全修复：`summary_api_key` 留空时只复用精确匹配的 DeepSeek 官方供应商（provider 含 deepseek 且 api_base 为 api.deepseek.com），不再拿 provider_sources 的第一条 key。
- 安全修复：`bili_cookie` 留空时只匿名访问，不再读取 `astrbot_plugin_bilibili_ai_bot` 的私有凭据文件。

## v1.1.1

- 插件更名为 astrbot_plugin_dailycs2_news（显示名「QQ机器人每日CS2资讯」），聚焦每日CS2 资讯。

## v1.1.0

- 每日 CS 资讯改为从 B 站 UP 主「每日CS2」当天视频提取文案并总结：
  优先取 B 站官方字幕，无字幕时用 ffmpeg 截帧 + Windows OCR 识别底部烧录字幕。
- `/资讯` 支持指定日期（`/资讯 2026-12-25`、`/资讯 昨天`、`/资讯 3天前`），历史结果存到
  `news_history/<日期>.json`。
- `/资讯 推送` 立即推送、`/资讯 目标` 查看同步时间与推送目标。
- 当天视频未发布时每 30 分钟自动重试，直到 21:00；抓不到则回退 RSS 资讯源。
- OCR 性能优化：一次 PowerShell 进程批量识别多页、连续相同字幕帧去重
  （实测 16s → 4.5~8.7s）。
- 新增配置项 `bili_cookie`（留空尝试读取 `astrbot_plugin_bilibili_ai_bot` 的 Cookie）、
  `dailycs2_*`、`summary_*`、`ffmpeg_path`、`ocr_ps_path`。

## v1.0.0

- 初版：`/搜`（Bing RSS）、`/网页`（正文抽取）、`/资讯`（RSS + Bing 兜底）。
