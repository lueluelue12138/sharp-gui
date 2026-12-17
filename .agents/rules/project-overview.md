# 项目架构总览

## 架构模式

Sharp GUI 采用 **前后端分离 + 双前端模式** 架构：

```
┌─────────────────────────────────────────────────┐
│  浏览器（桌面 / 移动端 / VR）                      │
│  ┌───────────────────┬────────────────────────┐  │
│  │  React 19 前端     │  Three.js + Spark 渲染  │  │
│  │  (Zustand + i18n) │  (WebGL / WebXR)       │  │
│  └────────┬──────────┴─────────┬──────────────┘  │
│           │ fetch              │ .ply/.splat      │
└───────────┼────────────────────┼──────────────────┘
            │ /api/*             │ /files/*
┌───────────┼────────────────────┼──────────────────┐
│  Flask 后端 (app.py 兼容入口 + backend/ 包)        │
│  ┌────────┴───────┐  ┌────────┴──────────────┐   │
│  │  routes/API     │  │  static files service │   │
│  │  + security     │  │  (白名单服务根)        │   │
│  └────────┬───────┘  └───────────────────────┘   │
│           │ services / PathContext / TaskManager  │
│  ┌────────┴───────────────────────────────────┐  │
│  │  TaskManager (queue.Queue + threading.Lock) │  │
│  │  → image_sharp: sharp predict               │  │
│  │  → video_3dgs: COLMAP + Brush  │  │
│  └────────────────────────────────────────────┘  │
└───────────────────────────────────────────────────┘
            │ subprocess
┌───────────┴───────────────────────────────────────┐
│  AI / reconstruction engines                       │
│  Apple ml-sharp；Brush；COLMAP          │
└───────────────────────────────────────────────────┘
```

## 双前端模式

通过环境变量 `SHARP_FRONTEND_MODE` 切换：

| 模式 | 值 | 说明 |
|------|----|------|
| **React**（默认） | `react` | 现代 SPA，构建产物在 `frontend/dist/` |
| **Legacy** | `legacy` | 单文件版，`templates/index.html`（约 4,555 行） |

启动脚本 `run.sh` 通过 `--legacy` 参数切换。

## 目录结构

```
sharp-gui/
├── app.py                    # Flask 兼容入口：暴露 app，python app.py 时启动服务
├── backend/                  # 模块化后端包
│   ├── app_factory.py        #   create_app()：创建 Flask app、注册 hooks/routes、挂载 TaskManager
│   ├── server.py             #   run_server()、监听地址、HTTPS、重启支持
│   ├── runtime.py            #   环境变量、BASE_DIR、verbose 日志、Sharp 命令/设备解析
│   ├── config.py             #   config.json 读写与 access_control normalize
│   ├── paths.py              #   PathContext：workspace/inputs/outputs/cache 派生
│   ├── security/             #   LAN 门禁、权限矩阵、request hooks
│   ├── services/             #   模型资产/本地媒体图库、多图、视频与补拍重建、任务队列、自更新、导出、静态文件、文件夹选择
│   └── routes/               #   auth/gallery/model_assets/photo_gallery/video_reconstruction/tasks/settings/updates/files/export/frontend
├── config.json               # 旧包配置，默认仅用于首次导入用户全局配置
├── install.sh / install.bat  # 一键安装脚本（Python/Git/CUDA/依赖/模型/证书）
├── run.sh / run.bat          # 启动脚本（支持 --legacy）
├── build.sh / build.bat      # 前端构建脚本
├── release.sh / release.bat  # 发布打包脚本
├── update.sh / update.bat    # 自动更新脚本
├── update-manifest.json      # 受版本控制的更新协议/运行时兼容契约
├── .sharp-gui-update/        # 安装级更新状态、缓存、锁与有界诊断（忽略提交）
├── .sharp-gui-tools/         # 固定 MinGit / Brush CLI 与来源、许可（忽略提交）
│
├── frontend/                 # React 前端
│   ├── src/
│   │   ├── api/              #   API 层（client.ts + 功能模块，含 modelAssets.ts/photoGallery.ts）
│   │   ├── components/       #   组件（auth/common/gallery/modelAssets/photoGallery/layout/viewer）
│   │   │   ├── common/       #     通用 UI：Button, Icons, ImageViewer, Loading, Modal, ConfirmDialog, SelectMenu, TextInputDialog
│   │   │   ├── auth/         #     局域网门禁：AccessGate, AccessSetupPrompt
│   │   │   ├── gallery/      #     模型图库：GalleryItem, GalleryList
│   │   │   ├── modelAssets/  #     模型资产库：LibraryView, Grid, Toolbar, DetailsPanel
│   │   │   ├── photoGallery/ #     本地媒体图库：PhotoAlbumList, PhotoGalleryView, PhotoMasonryGrid, PhotoToolbar
│   │   │   ├── layout/       #     布局：Sidebar, ControlsBar, Help, Settings, TaskQueue
│   │   │   └── viewer/       #     查看器：ViewerCanvas, QuickControls, ViewerRevealEffectsRail, GyroIndicator, VirtualJoystick, SpeedTooltip
│   │   ├── constants/        #   Spark / LoD / XR 相关常量
│   │   ├── hooks/            #   自定义 Hooks（useViewer, useXR, useKeyboard, useGyroscope, useJoystick, useGalleryVirtualizer 等）
│   │   ├── i18n/             #   国际化（index.ts + en.json + zh.json）
│   │   ├── store/            #   Zustand 状态管理（useAppStore.ts）
│   │   ├── styles/           #   全局样式（variables.css, animations.css, global.css）
│   │   ├── types/            #   TypeScript 类型定义
│   │   └── utils/            #   工具函数（camera.ts, format.ts, gallery.ts, modelAssets.ts, viewerRevealEffects.ts）
│   ├── vite.config.ts        #   Vite 配置（代理、分包、HTTPS）
│   ├── tsconfig.json         #   TypeScript 配置（strict mode）
│   └── eslint.config.js      #   ESLint flat config
│
├── templates/                # Legacy 单文件前端
│   ├── index.html            #   完整 Legacy SPA（约 4,555 行）
│   └── share_template.html   #   Spark 2.0 独立分享页模板（约 1,333 行）
│
├── static/lib/               # 预打包的 Three.js + GaussianSplats3D（Legacy 版本使用，不可修改）
├── tools/                    # 工具脚本
│   ├── detect_cuda.py        #   CUDA 版本检测
│   ├── download_model.py     #   模型下载（多源 + SHA256 校验）
│   ├── generate_cert.py      #   SSL 证书生成
│   ├── install_torch.py      #   CUDA/CPU PyTorch 安装选择
│   └── update.py             #   自动更新逻辑
│
├── ml-sharp/                 # Apple ML-Sharp 引擎（⚠️ 不可修改）
├── inputs/                   # 用户上传的图片
├── outputs/                  # 生成的 3D 模型（.ply + 自动转换 .spz）
├── model-assets/             # 导入模型与模型资产封面缓存（位于 workspace_folder）
├── .model-asset-library/     # 模型资产索引与用户编辑信息（位于 workspace_folder）
├── .video-reconstruction/    # 视频重建上传缓存、jobs 与独立补拍快照（位于 workspace_folder）
├── .photo-gallery-cache/     # 本地媒体图库 catalog、每相册索引、照片缩略图、视频 poster 与临时 ZIP（位于 workspace_folder）
├── openspec/                 # OpenSpec 变更与能力规格
└── docs/                     # GitHub Pages 产品介绍页
```

## 用户数据与运行时目录总表

Sharp GUI 没有数据库，所有持久化状态都落在文件系统。新增目录前必须先归类：随 `workspace_folder` 切换的用户数据、项目根部署配置/密钥、依赖目录，或本地构建缓存。

### Workspace 绑定数据

以下路径必须由 `backend/paths.py` 的 `PathContext` 或明确基于 `PathContext.workspace_folder` 的 helper 派生；Settings 切换工作目录后需要重启服务重建路径上下文，切回旧 workspace 应恢复旧状态。

| 路径 | 内容 | 备注 |
|------|------|------|
| `{workspace}/inputs/` | 上传图片、照片转 3D 队列输入副本 | 原始相册媒体不会直接搬进来，只有提交生成时复制 |
| `{workspace}/inputs/.thumbnails/` | 历史/模型缩略图缓存 | 属于 `/files/*` 允许服务根之一 |
| `{workspace}/outputs/` | 生成模型文件 | 当前主要包含 `.ply`、自动转换的 `.spz` 和同名 sidecar |
| `{workspace}/outputs/*.meta.json` | 生成模型来源元数据与重建摘要 | 记录视频来源、质量、实际引擎、受控源引用，以及资源参数、配准率和阶段耗时；响应不得暴露绝对磁盘路径 |
| `{workspace}/model-assets/imports/` | 导入的模型资产文件 | 只保存白名单格式，属于 `/files/*` 允许服务根之一 |
| `{workspace}/model-assets/thumbnails/` | 模型资产封面缓存 | 属于 `/files/*` 允许服务根之一 |
| `{workspace}/.model-asset-library/index.json` | 模型资产稳定身份、导入文件映射、标签、备注、封面和用户编辑信息 | 持久化状态文件而非可随意清理的缓存；不得加入静态服务白名单 |
| `{workspace}/.photo-gallery-cache/catalog.json` | 本地媒体图库相册摘要 | 进入图库后按需读写，可重建 |
| `{workspace}/.photo-gallery-cache/albums/` | 单相册媒体索引 | 普通分页/筛选/排序只读对应相册索引 |
| `{workspace}/.photo-gallery-cache/thumbnails/` | 照片缩略图缓存 | 可删除后重建，不影响原图 |
| `{workspace}/.photo-gallery-cache/video-posters/` | 视频 poster 缓存 | 可删除后重建，不影响原视频 |
| `{workspace}/.photo-gallery-cache/photo-gallery-*.zip` | 批量下载临时 ZIP | 响应结束后清理，启动/创建前可清理过期残留 |
| `{workspace}/.photo-gallery-cache/index.json` | 旧版图库缓存索引 | 仅作为兼容迁移来源，不应新增依赖 |
| `{workspace}/.video-reconstruction/jobs/` | 视频重建每任务工作目录 | 包含抽帧、位姿、训练、导出、中间日志；按保留策略清理 |
| `{workspace}/.video-reconstruction/projects/` | 与模型绑定的私有补拍数据 | 包含工作图、稀疏模型、数据库和摘要，随所属模型删除 |
| `{workspace}/.video-reconstruction/uploads/` | 拖入/上传视频的受控缓存 | 删除对应生成模型时可清理；本地相册源视频必须保持只读 |
| `{workspace}/.sharp-gui.lock` | 工作区实例锁 | 运行时互斥文件；是否占用以操作系统文件锁为准，残留文件可复用且必须忽略提交 |

### 项目根状态与依赖

活动配置位于系统用户目录（Windows `%LOCALAPPDATA%/SharpGUI`、macOS `~/Library/Application Support/SharpGUI`、Linux `$XDG_CONFIG_HOME/sharp-gui` 或 `~/.config/sharp-gui`），内容包含 workspace、门禁密钥、相册分桶和默认参数；锁与恢复备份同目录。换包沿用配置指向的原工作区，不复制媒体。可用 `SHARP_CONFIG_HOME` 覆盖目录，或 `SHARP_CONFIG_FILE` 完全隔离。详见 [配置与恢复说明](../../docs/global-configuration.md)。

以下路径位于项目根，不随 workspace 切换。它们也属于运行时或本机环境状态，必须保持 `.gitignore` 覆盖，并按敏感度控制访问。

| 路径 | 内容 | 备注 |
|------|------|------|
| `config.json` | 旧安装配置，默认仅作首次导入来源 | 原文件保留不反向同步；包含 session secret / access-code hash，不得通过 `/files/*` 暴露 |
| `cert.pem` / `key.pem` | 本地 HTTPS 证书与私钥 | 私钥敏感，不得服务、提交或打包进共享示例 |
| `sharp-gui-verbose.log` / `*.log` | 本地诊断日志 | 可能包含路径和错误上下文，默认忽略 |
| `venv/` | 主程序 Python 虚拟环境 | 依赖目录，不是用户 workspace 状态 |
| `.sharp-gui-tools/colmap/` | 原生 COLMAP 程序、DLL 和插件 | 不依赖视频 Python 虚拟环境；不跟 workspace 切换 |
| `ml-sharp/` | Apple ML-Sharp 引擎目录 | 上游依赖目录，不要修改内部文件 |
| `update-manifest.json` | 更新协议、portable runtime revision、默认分支、最低 Git 与受支持包目标 | **受 Git 跟踪**；每个可更新目标必须包含，不得加入 `.gitignore` |
| `.sharp-gui-update/` | 原子 `state.json`、最近检查目标、操作锁、有界诊断及不可变应用依赖集合 | 安装级状态；不随 workspace 切换，更新/失败恢复期间保留；删除依赖集合会导致应用无法加载锁定依赖 |
| `.sharp-gui-upgrade/` | 正式 Release 轻量升级工具的固定 helper 与完整性清单 | 解压到安装根；忽略提交，禁止通过 `/files/` 暴露；不属于 workspace |
| `.sharp-gui-tools/` | 固定 MinGit 与 `.sharp-gui-tools/brush/ooo-v1.2.0/` 的 Brush CLI | 工具安装器与便携包构建器拥有；保留来源、哈希和许可；代码更新/失败恢复不得替换或删除，不修改系统 PATH |
| `.portable-build/`、`.portable-smoke/`、`.portable-venvs/`、`portable-dist/` | 本地便携包构建缓存和产物 | 构建输出，不属于源码 |

维护要求：

- 新增持久化用户数据目录时，必须先判断是否应随 workspace 切换；如果应切换，统一从 `PathContext` 派生，并同步更新本表、`.gitignore`、README 和相关后端路径规则。
- 新增项目根配置、密钥、日志、依赖或构建输出时，必须在本表说明“不随 workspace 切换”的原因，并确认 `.gitignore` 覆盖。
- `/files/*` 白名单只表示允许浏览器读取的公开资源根，不等于用户数据目录清单；索引、配置、证书、源码和日志不得为了省事加入静态服务根。
- `.model-asset-library/index.json` 是导入资产身份和全部资产用户编辑信息的真相源。生成资产的文件派生摘要可由 `outputs/` 恢复，但生成资产的用户编辑、导入资产的稳定 ID、展示名和资料都不能仅凭文件名无损重建；缓存清理、迁移和故障恢复不得删除或静默覆盖该文件。
- Settings 切换到不同 workspace 前必须先尝试取得并释放目标工作区锁；目标已被其他实例占用时返回 409，且不得先修改 `config.json`。
- 目标工作区锁预检只用于保存前尽早反馈，不代表锁所有权已转移；重启后的新进程仍必须正式获取目标锁，获取失败时安全退出且不得开始清理或写入运行时数据。
- 图片与视频残留清理只能在 `TaskManager` 成功取得当前 workspace 的独占锁后执行；`create_app()`、模块导入及锁获取失败路径不得提前清理运行时文件。
- `.sharp-gui-update/` 与 `.sharp-gui-tools/` 不是 workspace 数据，不得由 `PathContext` 派生，也不得加入 `/files/*` 静态服务根；更新管理器、外部 updater、便携包构建器可维护相应目录，`tools/install_brush.py` 只维护固定 Brush 依赖目录。诊断状态不得保存凭据、任意命令或面向 API 暴露绝对路径。
- 便携包 staging 不得复制构建机残留的 `.sharp-gui-update/`；应创建干净基线并保留完整 MinGit 发行物和许可树。视频包还必须验证并复制固定 Brush 目录、`INSTALLATION.json`、Apache-2.0 许可、第三方声明和完整 `upstream-release/`；核心包不复制 Brush。卸载/完整换包可以移除依赖目录，普通代码更新和自动回滚不可以。

## 自更新兼容清单纪律

完整架构、开发、排障、测试和发布规则见 [self-update.md](self-update.md)。本节只保留项目级强制边界。

- `version.txt` 只表示正式 Release 基线；安装身份还必须包含精确 Git SHA，Latest 可显示为 `vX.Y.Z + N commits (abcdefg)`。
- `update-manifest.json` 是代码更新许可的显式契约。任何进入 `main` 且可能成为 Latest 的提交，都必须包含可识别清单与已构建的 `frontend/dist/`，并保持 `defaultBranch`、`minimumGitVersion` 和 `supportedPortableTargets` 与实际发行物一致。
- 改动更新状态格式、目标解析或事务协议且旧 updater 无法安全处理时，必须递增 `updateProtocolRevision`，并提供相应迁移或完整包边界。
- 只要代码需要不同的嵌入式 Python、PyTorch/CUDA、视频重建环境、Brush CLI、COLMAP/ffmpeg 或其它不可由代码 checkout 安全替换的便携运行时，就必须在**同一个提交**递增 `portableRuntimeRevision`。不得仅凭 changed-files 推断兼容。
- 使用 OOOBrush `ooo-v1.2.0` 和 COLMAP `4.2.1-runtime.2` 的视频包需要 `portableRuntimeRevision` 8。发布前须独立验证完整便携包，旧包无法通过代码更新补齐原生依赖。
- 基础运行环境必须符合目标 `portableCompatibility` 的显式基线和能力声明；历史目标未声明新规则时保留旧兼容判断。清单缺失/非法、基础能力不符或缺前端时在 checkout 前拒绝；应用小依赖走精确锁与隔离事务，不以数字不相等自动要求完整包。
- Stable 只指受信任仓库中版本号最高的正式 `vX.Y.Z` 标签；Latest 只指该仓库 `main` 的精确提交。两者都只能应用后端最近解析并验证过的目标 SHA。

## 关键依赖版本

### 前端 (package.json)

| 依赖 | 版本 | 说明 |
|------|------|------|
| react / react-dom | ^19.2.0 | UI 框架 |
| zustand | ^5.0.10 | 状态管理 |
| three | ^0.180.0 | 3D 渲染引擎 |
| @mkkellogg/gaussian-splats-3d | - | 已移除，替换为 Spark |
| @sparkjsdev/spark | ^2.0.0 | WASM 加速高斯溅射渲染器（稳定版） |
| i18next | ^25.8.0 | 国际化核心 |
| react-i18next | ^16.5.3 | React 绑定 |
| typescript | ~5.9.3 | 类型系统 |
| vite | ^7.2.4 | 构建工具 |
| eslint | ^9.39.1 | 代码检查 |

### 后端

| 依赖 | 说明 |
|------|------|
| Python 3.10~3.13 | 运行环境 |
| Flask | Web 框架 |
| Pillow (PIL) | 图片处理 / 缩略图 |
| numpy | PLY 数据处理 |
| plyfile | PLY 文件解析 |
| ml-sharp (sharp CLI) | AI 推理引擎 |
| ffmpeg / ffprobe | 视频重建抽帧、元数据、poster 和源视频缩略图 |
| OOOBrush ooo-v1.2.0 | 默认多视角 3DGS 训练引擎，固定发布二进制与哈希，由 `tools/install_brush.py` 安装。CLI 自报 1.0.0 |
| 原生 COLMAP / FFmpeg / Brush | 当前唯一视频重建路线；主 ml-sharp 的 gsplat 仍用于图片推理 |
| COLMAP | 两种视频路线的相机位姿与稀疏几何估计 |
| pytest | 后端开发/重构验证（仅开发依赖，见 `requirements-dev.txt`） |

## 环境变量

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `SHARP_FRONTEND_MODE` | `react` | 前端模式：`react` 或 `legacy` |
| `SHARP_CONFIG_FILE` | 不设 | 完全独立的配置文件，优先于全局配置及迁移；建议使用绝对路径 |
| `SHARP_CONFIG_HOME` | 系统用户目录 | 全局配置目录覆盖，必须为绝对路径；全新默认工作区在其 `workspace/` 下 |
| `SHARP_DEBUG` | 关闭 | 设为 `1` 开启 Flask 调试器 + 源码热重载（向客户端返回堆栈、暴露交互式调试器、改 `.py` 自动重启）。有安全风险，仅本机排障使用 |
| `SHARP_VERBOSE` | 关闭 | 设为 `1` 开启详细诊断日志文件，`run.sh --verbose` / `run.bat --verbose` 会设置 |
| `SHARP_LOG_LEVEL` | `INFO`（verbose 时 `DEBUG`） | 应用日志级别 |
| `SHARP_HTTP_LOGS` | 关闭 | 设为 `1` 时输出 Werkzeug HTTP 请求日志；默认关闭以避免缩略图/轮询请求刷屏 |
| `SHARP_LOG_FILE` | `sharp-gui-verbose.log` | 详细诊断日志输出路径 |
| `SHARP_BIND_HOST` | 跟随门禁设置 | 覆盖监听地址；不设时由 `lan_bind_enabled` 决定（开 `0.0.0.0` / 关 `127.0.0.1`） |
| `SHARP_LAN_IP` | 自动检测 | 局域网访问 IP |
| `SHARP_DEVICE` | 自动选择 | 推理设备：`cpu` / `cuda` / `mps` |
| `SHARP_BRUSH_EXECUTABLE` | 固定安装目录优先 | 源码安装可显式指定 Brush CLI；便携包构建只接受固定版本目录和有效安装凭据 |
| `PYTHONHTTPSVERIFY` | `0`（安装时） | 绕过 SSL 验证（企业/学校网络） |

> `SHARP_DEBUG` 同时控制调试器、堆栈泄露与源码热重载（三者都需要 reloader 关闭才能让 `/api/restart` 正确重新绑定监听地址，详见 backend-guide）。默认全部关闭；`SHARP_DEBUG=1` 时全部开启，仅本机排障使用。

## 端口与协议

- 默认端口：**5050**
- HTTPS：自动检测项目根目录下 `cert.pem` / `key.pem`
- 开发代理：Vite dev server 将 `/api` 和 `/files` 代理到 `localhost:5050`
- 监听地址由 `access_control.lan_bind_enabled` 决定：`true` → `0.0.0.0`（局域网可达），`false` → `127.0.0.1`（仅本机）；`SHARP_BIND_HOST` 可覆盖。
- 可选局域网门禁由 `access_control.enabled` 控制。HTTPS 负责传输加密，访问码负责浏览资格；owner-only 写操作仍只接受 localhost。
- `/files/*` 静态服务仅限白名单根（`outputs/`、历史缩略图、`model-assets/imports/` 与 `model-assets/thumbnails/`），敏感文件（`config.json`、`.model-asset-library/index.json`、证书私钥、`app.py`）一律拒绝，且不随门禁开关放宽。

## 3D 渲染引擎迁移说明

项目 3D 渲染层已从 `@mkkellogg/gaussian-splats-3d`（已停止维护）迁移至 `@sparkjsdev/spark` 2.0 稳定版：

- **React 前端**（`frontend/`）：使用 Spark（SplatMesh + SparkRenderer + LoD + RAD 可选流式加载），支持 PLY / SPLAT / SPZ / RAD
- **Legacy 前端**（`templates/index.html` + `static/lib/`）：仍使用预打包的 GaussianSplats3D，不修改
- **导出分享**（`share_template.html`）：已迁移到 Spark 2.0，后端将 Three.js / OrbitControls / Spark 作为 data URL 嵌入独立 HTML

## 模型与本地媒体图库

- 后端推理仍生成 `.ply` 原始模型。
- 生成完成后自动转换 `.spz` 紧凑模型；用户设置可在 PLY / SPZ 之间选择默认查看和下载格式。
- 模型资产库通过 `/api/model-assets` 统一展示生成模型与导入的 PLY/SPZ/SPLAT/RAD；旧 `/api/gallery` 仍作为兼容模型列表保留，不应继续承载导入、详情面板、筛选排序等新主路径。
- 模型资产导入文件写入 `{workspace}/model-assets/imports/`，模型封面写入 `{workspace}/model-assets/thumbnails/`，索引和用户编辑信息写入 `{workspace}/.model-asset-library/index.json`；这些路径必须由 `PathContext` 派生，不得在前端或路由层拼接绝对路径。
- 模型资产库的运行时数据必须随 Settings 的 `workspace_folder` 切换；切换工作目录保存后需要重启服务以重建 `PathContext`，重启后读取新 workspace 的 `model-assets/` 与 `.model-asset-library/`，切回旧 workspace 应恢复旧 workspace 的资产状态。
- 模型资产库主区域使用游标式滚动增量加载，不显示分页器或每页数量选择。筛选或排序变化重置查询游标；网格密度只改变展示列数并保留已加载数据、游标和浏览位置，三者都不得触发同步全目录重扫。
- 模型资产列表应复用按 workspace 维护的摘要快照或增量索引；首次迁移、显式刷新以及生成、导入、删除、资料或封面写入负责建立或失效快照，后续游标页、筛选和排序不得再次逐文件扫描/stat 完整 `outputs/`。
- `model_format` 用户偏好保存在活动配置 `runtime.get_config_file()` 中，只覆盖 PLY/SPZ。模型资产打开、下载和近期模型展示应通过 `resolveModelAssetSource` 或等价逻辑显式传递该偏好，并在首选格式缺失时回退到资产可用文件；后端无 `format` 参数时的兼容优先级与用户偏好是两个不同概念。
- Viewer 当前模型必须带来源判别：`gallery`、`model-asset-generated`、`model-asset-imported` 或 `temporary`。旧图库或任务刷新只能协调 `gallery` 来源，不能清空正在查看的资产库模型或临时 Blob；所有入口还必须传递真实文件大小和最终打开格式。
- 旧 `/api/export/<id>` 与分享链路只认识受控生成结果。生成资产可复用旧导出/分享；导入资产和临时预览在没有专用受控导出实现前只能打开、下载或加入资产库，相关导出/分享入口必须禁用或省略，不能把导入 asset id 或 Blob id 传给旧接口。
- 导入文件的用户可见原始名称与物理存储名必须分离：原始 basename、Unicode 展示名和下载名应保留，受控目录中的物理文件名使用安全唯一名称；稳定 asset id 不由展示名或客户端路径决定。
- 模型资产详情可从 PLY/SPLAT 解析部分点数或属性；SPZ/RAD 的包围盒、坐标系、LoD、chunk 等高级信息只有 sidecar 或源格式明确提供时才展示，不能为了填空伪造“计算结果”。
- 近期模型侧栏是资产库的辅助入口：可独立滚动增量查询，同时保持“近期模型/查看全部”和底部“储存占用”区域固定；按钮样式复用现有 hover/focus 图标按钮，不做共享胶囊背景。
- 视频重建生成的模型也写入 `outputs/`，并额外写入同名 `.meta.json` 记录来源视频、模式、质量、引擎和受控源视频引用；前端不得看到绝对磁盘路径。
- 视频生成模型应复用现有模型图库：缩略图优先使用源视频封面帧；hover 操作中可提供原视频预览入口；删除拖入视频生成的模型时可清理受控上传缓存，但不得删除本地相册原视频。
- 视频重建目标环境为 Windows + NVIDIA RTX 5070 Ti Laptop GPU 12GB。合成数据用于回归，画质与速度对比须标注实际输入、引擎版本、硬件、评测方法和局限性。
- 图库响应包含原图 URL、缩略图 URL、PLY/SPZ 大小与版本戳；缺失缩略图会在请求时限量修复。
- React 图库使用虚拟滚动和缩略图加载状态，避免大量模型时滚动卡顿。
- 本地媒体图库通过 `photo_gallery_roots_by_workspace` 配置多个目录，并**按工作目录分桶记忆**（键为归一化后的工作目录路径）；每个目录作为一个相册展示，图片缩略图或视频 poster 可作为封面。切换工作目录时只展示对应桶的相册，切回原目录即可恢复，与模型列表绑定 `{workspace}/outputs` 的行为一致；旧的顶层 `photo_gallery_roots` 会在启动或切换工作目录前自动迁移到对应桶。
- 本地媒体图库启动时只加载认证、设置、模型等必要数据；不得因为配置了大量相册而阻塞应用 boot。相册摘要应在进入图库视图后按需加载。
- 本地媒体图库缓存采用 `{workspace_folder}/.photo-gallery-cache/catalog.json` 保存相册摘要，`albums/<album_id>.json` 保存单相册媒体索引；普通相册列表只读 catalog，普通分页/筛选/排序只读单相册索引，不应触发目录扫描。
- 媒体列表 API 支持 `type=all|photo|video`，仅返回分页元数据、照片缩略图 URL、视频 poster URL 和播放/下载 URL；预览和下载再加载原图或视频流。
- 视频预览使用原生 `<video>` + 自定义控制层，播放 URL 为短期签名的路径式 `/api/video-play/<video_id>/<play_token>/<filename>`；下载仍走 `/api/video-original/<video_id>?download=1` 的正常权限。
- 本地媒体 `media_id` 应能解析出 `album_id`，后端通过相册索引反查相对路径，并再次校验文件仍位于配置 root 内；避免为媒体解析重新引入全局可变查找表。
- 照片缩略图、视频 poster、catalog、每相册索引和批量下载临时 ZIP 写入 `{workspace_folder}/.photo-gallery-cache/`，可删除后重建，不影响原始媒体；删除相册时会清理该相册对应缩略图/poster。
- 照片可单张或多选批量加入现有 3D 生成队列，后端会验证 photo id 属于已配置 root 后复制到 `inputs/`。
- 局域网门禁开启时，模型/媒体列表、预览、下载、导出与 `/files/*` 需要访问码会话；门禁关闭时这些读取恢复开放，但设置、删除、目录管理、重启等仍限制 localhost owner。
- 远程生成/照片转 3D 默认 owner-only；只有门禁开启且 `allow_remote_generation=true` 时，已解锁远程设备才可提交。
- 视频重建 API 与拖入视频上传 API 同样走生成权限矩阵：owner 默认可用；远程仅在门禁开启且允许远程生成时可提交。

## 视频 3DGS 重建

默认 Brush 路线：

```
相册或上传的照片、视频、混合素材、可选父模型
  → ffprobe/ffmpeg 元数据与抽帧，照片 EXIF 校正和透明遮罩
  → 特征检索、COLMAP 位姿估计与配准检查，补拍时校验原位姿
  → Brush CLI 高斯优化与 PLY 导出
  → 可选主体裁剪（仅显式 object）
  → 保留球谐系数的 ply_to_spz 压缩
  → outputs/ + 重建诊断 sidecar + 模型图库 + Spark Viewer
```

固定 Brush 安装目录为 `.sharp-gui-tools/brush/ooo-v1.2.0/`，原生 COLMAP 位于 `.sharp-gui-tools/colmap/`。单视频使用已有接口，多视图与补拍使用 `/api/video-reconstructions/materials`。进度通过 `/api/tasks` 提供，任务详情支持键盘打开和实时更新。

开发约束：

- 默认输出名使用源视频同名 stem；只有冲突时追加 `-2`、`-3` 等唯一后缀，不把质量档、帧数或 cleanup 作为用户可见后缀。
- `auto` / `environment` 模式保留原始导出几何；只有显式 `object` 才进行主体裁剪，并保留任务中的原始 PLY。
- 视频统一使用 `brush`，后端 `auto` 仅作为 Brush 别名。旧配置自动迁移，显式 `stable` / `splatfacto` 请求拒绝。
- Brush 的训练分辨率表示长边上限，不放大小图；依显存约束选档，不得再用隐含二次下采样降低实际训练像素。
- 视频至少配准 8 帧，含照片时至少配准 2 个视角。总配准率至少 50%，稀疏点云非空。补拍至少要有 1 个新视角加入原场景。最多进行一次扩大匹配或补密，低于 80% 应保留明确警告。
- 重建摘要保存在输出 sidecar，记录资源参数、抽帧/注册帧数、配准率、阶段耗时和实际引擎；即使中间 jobs 被清理仍能用于诊断。
- 依赖检测使用进程级异步缓存：后端启动后后台预热一次，Settings 可用 `refresh=1` 手动重扫；首页、模型页、普通弹窗和任务创建不得同步重复扫描外部工具。
- Viewer 对视频重建模型的坐标适配应优先保持 camera/OrbitControls 的干净默认状态；当前策略是在模型侧隐藏预乘 orientation 修正视频形态 Y-front 模型，避免相机落入极点导致拖拽 roll。旧 ml-sharp 单图模型不得被该适配改变预览手感。
- Quick Controls 中的相机/模型调试读数可保留，便于后续排查新模型的坐标系、包围盒和交互问题。

## WebXR 支持

React 前端支持 WebXR 双模式：

| 模式 | Session Type | 适用设备 |
|------|-------------|---------|
| **VR** | `immersive-vr` | Quest 3/Pro、Vision Pro |
| **AR Passthrough** | `immersive-ar` | Quest 3/Pro（全彩透视）、Android Chrome |

核心实现在 `hooks/useXR.ts`，采用 Camera Rig 模式 + 高度校准。
