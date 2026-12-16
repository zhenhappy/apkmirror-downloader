# APKMirror Downloader

通过真实浏览器（Patchright + 系统 Chrome）绕过 Cloudflare 防护，自动从 APKMirror 下载 Android 应用安装包（.apkm/.apk）。

支持两种形态：

- **macOS / Linux 本机直跑**（Python + 本机 Chrome）
- **Docker 镜像**（内置 Xvfb 虚拟屏幕，专为无显示器的 NAS 设计，已在群晖 DS918+ 验证）

## 特性

- **过 Cloudflare**：有头浏览器跑在 Xvfb 虚拟屏幕上，对 CF 来说是标准真人浏览器；Turnstile 勾选框自动点击
- **网络层广告拦截**：36 条域名规则在请求层掐断广告（doubleclick/mgid/taboola 等），从源头避免广告浮层吞掉下载点击
- **Clash 自愈**：下载失败自动触发 Clash 外部控制器 —— 刷新订阅、60+ 节点重测速、自动切到最快存活节点（URLTest/Selector 组都支持）
- **三级下载兜底**：页面点击 → 503 限流识别（APKMirror 按 IP 限流，快速走 API 直连）→ 清浮层重点击，共 3 轮整页重试
- **智能重命名**：文件名取自页面标题（如 `WhatsApp 2.26.48.77.apkm`），告别 `com.whatsapp_2.26.48.77-264807700_4arch...` 天书
- **调试日志**：`debug.log` 记录全部请求/响应/下载/弹窗事件，失败可离线回放分析

## 背景：为什么这么复杂

APKMirror 的防护组合拳（也是本项目的踩坑史）：

| 防护 | 对策 |
|---|---|
| Cloudflare JS 挑战 + Turnstile | 有头 Chrome（Xvfb 虚拟屏幕），自动点击 checkbox |
| 下载接口按 IP 限流（503） | Clash 自愈换出口 + API 直连兜底 |
| 广告浮层遮挡/吞点击 | 网络层拦截 + DOM 清理双保险 |
| 版本列表软限制（首次加载为空） | 检测空列表自动整页重试 |

## Docker 镜像

```bash
docker pull zhenhappy/apkmirror-downloader:latest
```

架构 linux/amd64（群晖 plus 系列、x86 NAS、普通 Linux 服务器均可）。版本 tag 采用语义化（`1.0`/`1.1`/`1.2`...），由仓库根目录 `VERSION` 文件驱动，`latest` 始终跟随最新发布；push 到 main 会自动构建发布（GitHub Actions）。

### 群晖快速开始

```bash
docker run --rm \
    -v /volume1/docker/apkmirror-downloader/downloads:/home/downloader/downloads \
    -v /volume1/docker/apkmirror-downloader/pw-profile:/home/downloader/.pw-profile \
    zhenhappy/apkmirror-downloader:latest \
    whatsapp-inc/whatsapp-messenger \
    --proxy http://192.168.31.50:7893 \
    -o /home/downloader/downloads
```

> ⚠️ 挂载目录需要 `chown -R 1000:1000 <目录>`（容器内以 uid=1000 的 downloader 用户运行）

### 一键脚本示例（下载 + 搬运到目标目录）

参考 [download-whatsapp.sh.example](./download-whatsapp.sh.example)，一次下载多个应用并 root 搬运到任意目标目录（绕过 NAS 目录 ACL 限制）。

## 本机直跑（macOS/Linux）

```bash
# 自引导: 首次运行自动创建 venv 并安装依赖, 直接跑即可
python3 apkmirror-downloader.py whatsapp-inc/whatsapp-messenger-business
```

要求：系统已安装 Google Chrome（Patchright 使用真实 Chrome 通过率最高）。

## 用法

```
target 支持三种写法:
  1. 应用 slug:       <org>/<repo>      -> 自动解析版本列表, 默认下载最新稳定版
  2. 发布页 URL:      以 -release 结尾   -> 自动选择 universal (无则 bundle)
  3. 最终下载页 URL:  以 -android-apk-download 结尾 -> 直接下载
```

| 参数 | 说明 |
|---|---|
| `-v 2.26.48.74` | 指定版本 |
| `-b` | 下载最新 beta（默认跳过 beta） |
| `-a arm64-v8a` | 指定架构变体（默认 universal） |
| `-o <dir>` | 输出目录 |
| `--proxy URL` | 代理（http/socks5），启动前自动预检并打印出口 IP |
| `--debug` | 全量调试日志（请求/响应/下载/弹窗事件） |
| `-n` | dry-run，只解析不下载 |
| `--hidden` | macOS 上窗口移到屏幕外（Linux Docker 下无需） |

### Clash 自愈（可选，强烈建议）

下载轮次失败时自动刷新订阅 + 测速 + 切换最快节点：

```bash
docker run ... \
    -e CLASH_API=http://192.168.31.50:9097 \
    -e CLASH_SECRET=你的密钥 \
    ...
```

要求 Clash（mihomo 系）外部控制器监听 `0.0.0.0`，`secret` 与配置一致。未配置时行为不变。

**环境变量说明**：

| 变量 | 必填 | 说明 |
|---|---|---|
| `CLASH_API` | 是 | 外部控制器地址 |
| `CLASH_SECRET` | 是 | 控制器密钥 |
| `CLASH_GROUP` | 否 | 指定测速/切换的**分组名**，支持子串匹配（`自动` 命中 `自动选择`） |

> ⚠️ **强烈建议设置 `CLASH_GROUP`**：不指定时自动探测"节点最多的组"并**修改其选中节点**——如果你日常手机/电脑走的就是这个组，会被跟着切换。最佳实践是在 Clash 配置里建一个专用分组（如 `apkmirror` 的 URLTest 组），然后 `-e CLASH_GROUP=apkmirror`，下载器的测速/切换只影响这个组。
>
> 测速 URL 固定为下载目标页（APKMirror），保证选出的节点就是"访问 APKMirror 最快"的，无需配置。

## 注意事项

- **别频繁重试**：连续失败会触发 IP 级封锁（有头也过不了），等 15~30 分钟
- **profile 持久化**：挂载 `.pw-profile` 复用 CF cookie，第二次起过 CF 快很多
- **内存**：Chrome 至少留 1.5GB 余量
- **ARM 机型**：装不了 Google Chrome，不适用
- `_XSERVTransmkdir: ERROR` 是 Xvfb 非 root 运行的正常输出，无害

## 文件说明

```
apkmirror-downloader.py      # 主体脚本 (本机直跑, 自引导 venv)
Dockerfile / entrypoint.sh   # Docker 镜像 (Xvfb + Chrome + 自动清 Singleton 锁)
deploy-synology.md           # 群晖部署细节
download-whatsapp.sh.example # 一键下载+搬运脚本模板
VERSION                      # 当前版本号, CI 以此打镜像 tag
.github/workflows/           # CI: push 自动构建镜像 + 同步 README 到 Docker Hub
```

## 版本历史

| 版本 | 主要变化 |
|---|---|
| 1.2 | `CLASH_GROUP` 环境变量：指定测速/切换的分组名（支持子串匹配），不误伤日常使用的代理组 |
| 1.1 | 移除冗余的 Chrome 手动依赖清单（-160MB），改由 chrome deb 的 Depends 自动拉齐 |
| 1.0 | 首个发布：CF 过防、广告拦截、Clash 自愈、3 轮重试、debug.log |

## License

MIT
