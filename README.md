# douyin-extract

一个将抖音视频自动提取元信息、语音转文字，并按结构化 Markdown 规范一键落盘到 Obsidian 知识库的命令行工具。

## 特性

- **多格式链接解析**：支持标准 `/video/<id>`、短链 `v.douyin.com`、收藏夹 `modal_id` 链接、纯视频 ID，以及直接粘贴移动端整段分享文案。
- **Playwright 媒体抓取**：自动定位本机 Playwright Chromium，监听多域名 CDN 流地址并识别登录墙 / 验证门控状态。
- **双引擎语音转录**：
  - 默认 **SiliconFlow SenseVoice**（30s 分段、指数退避重试、断点续传，**自动重试失败分段且保持段落顺序**，自动清洗标签与孤立标点）；
  - 可选本地 **OpenAI Whisper** 离线兜底（`--engine whisper`）。
- **Cookie 健康检测与刷新**：支持检查关键 Cookie 过期与老化状态，以及无头 / 有头可见窗口手动登录刷新。
- **Obsidian 知识库直通**：自动保存原始 `raw/douyin/<video_id>/` 数据、生成带完整 YAML Frontmatter 的 `Clippings/<标题>.md`，并幂等更新 `wiki/INDEX.md` 待整理队列与 `log.md`（内置重复视频保护）。
- **批量容错队列**：单条失败不中断整体；触发验证门控时优雅中止并将剩余链接写入 `failed_urls.txt` 便于刷新后一键续跑。

## 目录结构

```text
douyin_extract/
├── dy.cmd                    # Windows 快捷入口
├── config.example.yaml       # 配置模板（复制为 config.yaml 使用）
├── .env.example              # API Key 模板（复制为 .env 使用）
├── douyin_cli/               # Python 核心 CLI 包
│   ├── __main__.py           # 命令行子命令入口
│   ├── config.py             # 配置、密钥查找与 Chromium 自动发现
│   ├── url_parser.py         # 分享文案 / 短链 / modal_id 解析与去重
│   ├── cookie_manager.py     # Netscape Cookie 检查与刷新
│   ├── extractor.py          # Playwright 提取桥接与状态判定
│   ├── downloader.py         # 视频下载与 ffmpeg 音频处理
│   ├── transcriber.py        # SiliconFlow 分段续传 + Whisper 引擎
│   ├── cleaner.py            # SenseVoice 标记清洗与安全文件名
│   ├── obsidian_exporter.py  # Obsidian Clippings / raw / INDEX / log 导出
│   └── batch_runner.py       # 单条与批量队列编排
├── node_extractor/           # Playwright Node 提取模块
│   ├── common.js
│   ├── extract.js
│   └── refresh_cookies.js
└── tests/                    # unittest 自动化测试
```

## 快速开始

### 1. 安装依赖

```powershell
# Python 依赖（Python 3.10+）
pip install -e .
# 如需本地 Whisper 兜底：
# pip install -e .[whisper]

# Node / Playwright 依赖
npm install
npx playwright install chromium
```

### 2. 配置本地参数与密钥

```powershell
copy config.example.yaml config.yaml
copy .env.example .env
```

- 在 `config.yaml` 中设置 `paths.obsidian_vault`（指向你的 Obsidian 仓库根目录；留空则仅本地转录）。
- 在 `.env` 或系统环境变量中设置 `SILICONFLOW_API_KEY`。
- `config.yaml`、`.env`、`cookies.txt` 均已被 `.gitignore` 忽略，不会被提交到 Git。

### 3. 自检与常用命令

```powershell
# 环境自检
.\dy.cmd doctor

# 检查 / 刷新 Cookie
.\dy.cmd cookie check
.\dy.cmd cookie check --probe
.\dy.cmd cookie refresh --headed

# 单条处理（直接粘贴链接或整段分享文案）
.\dy.cmd run "https://www.douyin.com/video/7660875303849583035"
.\dy.cmd run "https://v.douyin.com/xxxxx/" --engine whisper

# 批量处理（每行一条链接或分享文案）
.\dy.cmd batch urls.txt

# 复用本地缓存重新导出到 Obsidian
.\dy.cmd export 7660875303849583035
```

> 所有主要命令均支持 `--json` 输出，便于被 AI Agent / Skill（如 `douyin-to-wiki`）直接调用与解析。

## 运行测试

```powershell
npm run check
python -m unittest discover -s tests -v
```
