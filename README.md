# 个人 AI 视频制片总控台

[English](README_EN.md)

一套在本机运行的短视频工作台，把选题、口播脚本、声音、竖屏画面、审片和交付接到同一个项目里。

界面采用 Apple HIG 风格的侧栏、卡片与检查器布局。浅色和深色默认跟随系统，也可在界面切换并记住选择。

## 30 秒启动

在仓库目录运行，Python 3.9+ 即可打开工作台，无需安装 Python 包。

```sh
./start.sh
# 也可以直接运行
python3 -B server.py --port 8899
```

打开 <http://127.0.0.1:8899>。声音处理需要 FFmpeg 和 ffprobe。静帧和视频渲染还需要 Node.js 22+、Chrome 或 Chromium，以及本机中文字体。macOS 的试听人声使用系统 `say`，Linux 安装 `espeak-ng` 后可生成普通话试听，也可直接上传音轨。

## 编导台 → 制片台

1. **选题与开场**　用热点、灵感或自带素材起一个选题，比较开场再展开口播。
2. **定稿与建项**　检查脚本、口播时长和随变提醒，确认后送入制片台。
3. **声音先行**　上传人声或合成试听，调整分句、配乐与音效，生成字幕和时间轴。
4. **画面与审片**　选母版生成静帧、15 秒预览或全片，比较版本、在画面上批注并导出返修单。
5. **发布与剪辑交付**　生成成片、发布检查清单、剪映草稿、FCPXML 和手动分轨包。

## 8 套原生 9:16 画风

所有竖屏母版均为 1080 × 1920，自带 Canvas 动效，内置共享时间轴与渲染工具。点击画风名称查看示意图。

| 画风 | 画面特点 | 适合 |
| --- | --- | --- |
| [胡泊电影科普](skins/previews/胡泊电影科普.jpg) | 皱纸纹理、撞色剪贴与定格动效 | 职场故事、反差开场 |
| [复古剪纸](skins/previews/复古剪纸.jpg) | 石雕、撕纸和高对比构图 | 概念拆解、知识科普 |
| [超现实拼贴](skins/previews/超现实拼贴.jpg) | 马克笔、手写标题和卡点批注 | 教程、手账式复盘 |
| [手绘笔记](skins/previews/手绘笔记.jpg) | 深色界面、发光连线与数据层 | AI 工具、功能演示 |
| [黑底科技](skins/previews/黑底科技.jpg) | 立体卡片、角色和物件转场 | 科学实验、产品原理 |
| [立体卡通](skins/previews/立体卡通.jpg) | 平面图标、色块与流程连线 | 操作步骤、前后对比 |
| [扁平流程图](skins/previews/扁平流程图.jpg) | 报刊分栏、长宋标题和剪贴 | 热点盘点、行业观察 |
| [复古报刊](skins/previews/复古报刊.jpg) | 霓虹灯管、夜城和数字故障 | 虚拟世界、未来题材 |

## 配置

| 设置 | 用法 |
| --- | --- |
| 脚本生成 | 默认使用本地快速模式。需要模型时，在偏好设置选择 OpenAI 兼容接口并填写 Base URL、模型和密钥，或安装并登录 Codex CLI。 |
| MiniMax | 在偏好设置填入自己的 API Key 和音色 ID。也可在启动前设置 `MINIMAX_API_KEY`、`MINIMAX_VOICE_ID`，格式见 [.env.example](.env.example)。 |
| 浏览器 | 渲染器自动查找 Chrome 或 Chromium，也可设置 `CHROME_PATH` 指定可执行文件。 |
| 配乐和剪映 | 在偏好设置添加本地配乐和剪映草稿目录。可直接导出成片与分轨包，按需把草稿安装到剪映。 |
| 精细对齐 | 可选安装 `whisper-cli`，用 `WHISPER_CPP_MODEL` 指向模型文件。未配置时可用原有的对齐回退。 |

运行后的本地配置、灵感缓存和项目保存在 `data/`、`projects/`，其中的内容会被 Git 忽略。内置音效来自 Kenney Interface Sounds / Impact Sounds（CC0）。

## Docker

```sh
docker build -t ai-video-console .
docker run --rm -p 127.0.0.1:8899:8899 \
  -v ai-video-data:/app/data -v ai-video-projects:/app/projects \
  ai-video-console
```

镜像提供 Chromium、Node.js、FFmpeg、中文字体和 eSpeak NG，以普通用户运行。容器内的 Chromium 使用 `--no-sandbox`；按上面的命令仅在本机端口使用。剪映草稿可导出后取回本机，容器只能读取挂载进去的本地媒体路径。

开源代码及母版适用 [MIT 许可证](LICENSE)。
