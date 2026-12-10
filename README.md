# Peach MPV Bridge

为远程 / NAS Docker 部署的 [Peach](https://github.com/peach-mitao/peach) 提供完整的 **Windows `mpv.net` / `mpv` 外部播放器深度集成**：进度自动回传与断点续播、高 DPI 抗锯齿迷你交互浮窗、多卷/多版本播放列表、按当前 Peach 页面顺序跨媒体无缝切换，以及浏览器油猴增强脚本。

> **免责声明**：本仓库为独立的社区增强桥接工具，不修改 Peach 服务端源码，所有配置与鉴权令牌均保存在本机。

![Peach MPV Bridge 迷你浮窗预览](docs/overlay-preview.png)

---

## 核心功能

### 1. 网页端增强（Tampermonkey 油猴脚本 `peach-mpv-sync.user.js`）
- **点击封面直开 MPV**：列表页点击视频封面直接唤起本地 `mpv.net` 播放（点标题或展开图标仍照常进入详情页，多选模式不受影响）。
- **关闭网页内嵌播放器 + 持久化开关**：详情页默认禁用 `<video>` 流加载，既省带宽又彻底防止网页播放器覆盖 MPV 退出进度；右下角提供可收起控制栏随时一键切换。
- **封面状态角标**：
  - **未观看**：右上角折角标识，看过后自动消失。
  - **已看未评分**：右上角半透明虚线圆圈 `?`。
  - **1~5 星评分**：32px SVG 居中正圆形品质分色徽章（`1` 蓝 / `2` 绿 / `3` 紫 / `4` 金 / `5` 红）。
  - **多卷 / 多版本**：封面右上角按卷号/版号**竖向排开**全部状态。
- **携带当前页面顺序**：唤起 MPV 时自动附带当前页面筛选/排序后的前后媒体列表（前后各最多 60 个），供 MPV 内无缝切上一部/下一部。

### 2. MPV 播放回传与无缝切集（`launcher.py` + `tracking.py`）
- **实时进度回传与断点续播**：通过 mpv 命名管道 JSON IPC 按实际观看时长精准回传 `/api/play` 与 `/api/activity`，退出后自动校验服务端落盘位置。
- **多卷 & 多版本统一制度**：
  - 自动识别 Peach `part_group` 多卷组及同番号多版本，按顺序加载进 `mpv.net` 播放列表；
  - 本机记住上次退出时停留的卷/版本（`last-group-part.json`），下次点开直接续播；
  - 每卷/每版独立记录进度、评分、点赞、高潮、喜爱理由与删除状态。
- **按 Peach 页面顺序跨媒体切换**：在**同一个 `mpv.net` 窗口内原地替换**上一部/下一部媒体，不关窗口、不退全屏，切换前自动保存当前进度。
- **窗口标题栏元数据**：自动写入 `[番号 · 卷 2/5] · 演员 · 标题`。

### 3. 高 DPI 抗锯齿迷你浮窗（`overlay.py`）
- **视觉与跟随**：Windows Per-Monitor High-DPI + Win11 原生圆角 + Cairo 矢量抗锯齿渲染，半透明自动贴附在 `mpv.net` 右上角（鼠标悬停自动提亮），切到其他软件或关闭 MPV 时自动隐藏/退出。
- **内置全部高频交互**：
  - **‹ / ›**：按 Peach 当前页面顺序切换上一部 / 下一部媒体；
  - **卷/版胶囊**：左键下一卷/版，右键上一卷/版；
  - **1~5 星打分**（再次点击取消）；
  - **点赞**；
  - **高潮计数（🔥）**：左键 `+1`，右键撤销 `-1`；
  - **喜爱理由**：支持中文多行输入，停顿 1.2s / 失焦 / 收起 / 退出 MPV 自动保存；
  - **回收站（🗑）**：左键将**当前单个卷或单个版本**移入 Peach 回收站（绝不误删整组），右键一键还原；
  - 支持拖放位置与点击 `—` 折叠为迷你胶囊。

### 4. 快捷键（`peach_keys.lua`）
| 按键 | 功能 |
|---|---|
| `1` ~ `5`（主键盘 / 小键盘） | 直接评 1 ~ 5 星（全屏与浮窗收起时均有效） |
| `0` | 取消评分 |
| `A` / `D` | 后退 / 快进 5 秒（支持长按连发） |
| `W` / `S` | 前进 / 后退 1 分钟（支持长按连发） |
| `PageUp` / `PageDown` 或 `Alt + ←` / `Alt + →` | 按 Peach 当前页面顺序切换上一部 / 下一部媒体 |
| `<` / `>` | 切换同一视频的上一卷 / 下一卷（或上一版 / 下一版） |

---

## 安装与使用（Windows）

### 前置条件
- Windows 10 / 11
- [mpv.net](https://github.com/mpvnet-player/mpv.net)（或 `mpv`）
- Python 3.10+（推荐安装 `pycairo` 以获得最高级矢量抗锯齿渲染，例如 `pip install pycairo`）
- Firefox 或 Chrome + **Tampermonkey** 扩展

### 一键配置
1. 克隆或下载本仓库到本地固定目录（例如 `C:\Tools\peach-mpv-bridge`）。
2. 在该目录下打开 PowerShell 运行：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\setup.ps1
   ```
3. 按提示依次输入：
   - Peach 服务地址（例如 `http://192.168.1.100:8900`）
   - `mpvnet.exe` 路径（脚本会自动检测）
   - Peach API Token（在 NAS / 服务端执行 `docker exec peach peach token` 获取，本机使用 **Windows DPAPI** 加密保存为 `token.dpapi`）
4. 在 Tampermonkey 中安装 `peach-mpv-sync.user.js`（如 Peach 不在默认 `8900` 端口，请在 Tampermonkey 脚本设置中添加你的站点 `@match`），刷新 Peach 页面即可使用。
5. *(可选)* 将 `mpv.conf.example` 复制为 `%APPDATA%\mpv.net\mpv.conf`，获得硬解、512MiB 大缓存与播完停留在最后一帧（`keep-open=yes`）。

### 卸载 / 还原
```powershell
powershell -ExecutionPolicy Bypass -File .\uninstall.ps1
```

---

## 安全与隐私说明
- Peach API Token 仅通过当前 Windows 用户的 DPAPI 加密存于本机 `token.dpapi`，不写入注册表、不写入日志。
- `.gitignore` 默认排除 `config.json`、`token.dpapi`、`session-*.json`、`last-group-part.json` 与所有日志文件，防止误提交个人隐私。

## License
MIT
