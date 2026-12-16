# 群晖部署指南

## 原理

群晖 DSM 没有显示器也没有图形会话，但 Linux 的 **Xvfb** 可以在内存里造一块虚拟屏幕（虚拟帧缓冲），Chrome 以真"有头"模式跑在这块假屏幕上。对 Cloudflare 来说就是标准有头浏览器，通过率和本机一致。

```
Docker 容器
 ├─ Xvfb :99 (1440x900 虚拟屏幕)
 └─ Chrome (有头) → 显示到 Xvfb → 没有真显示器也无所谓
```

## 部署步骤（SSH 到群晖执行）

```bash
# 1. 把整个目录拷到群晖, 例如 /volume1/docker/apkmirror-downloader
#    scp -r ./apkmirror-downloader user@nas:/volume1/docker/

# 2. 构建镜像
cd /volume1/docker/apkmirror-downloader
docker build -t apkmirror-downloader .

# 3. 测试 (dry-run)
docker run --rm apkmirror-downloader \
    whatsapp-inc/whatsapp-messenger-business -n

# 4. 真实下载 (下载目录挂出来方便取文件)
docker run --rm \
    -v /volume1/docker/apkmirror-downloader/downloads:/home/downloader/downloads \
    apkmirror-downloader \
    whatsapp-inc/whatsapp-messenger-business -o /home/downloader/downloads

# 5. 需要代理时 (host.docker.internal 指向宿主机, 宿主机上跑着代理的情况)
docker run --rm \
    --add-host=host.docker.internal:host-gateway \
    -v /volume1/docker/apkmirror-downloader/downloads:/home/downloader/downloads \
    apkmirror-downloader \
    whatsapp-inc/whatsapp-messenger-business \
    --proxy http://host.docker.internal:7890 \
    -o /home/downloader/downloads

# 6. 一键下载 WhatsApp 双包并搬运到目标目录 (推荐, 需要 CLASH_API 时编辑脚本里的环境变量)
bash /volume1/docker/apkmirror-downloader/download-whatsapp.sh
```

## 参数对照

容器内不需要 `--hidden`（Xvfb 里本来就没有可见窗口），但传了也无害。其他参数全部透传可用：

| 本机用法 | 群晖用法 |
|---|---|
| `python3 apkmirror-downloader.py <target>` | `docker run --rm ... apkmirror-downloader <target>` |
| `--proxy http://127.0.0.1:7890` | `--proxy http://host.docker.internal:7890` + `--add-host=host.docker.internal:host-gateway` |
| `-o ./downloads` | `-o /home/downloader/downloads` + `-v` 挂载 |
| 不弹窗 | 天然不弹窗（Xvfb 虚拟屏幕） |

## 定时任务（可选）

DSM 控制面板 → 任务计划 → 新增 → 计划任务 → 用户定义的脚本：

```bash
docker run --rm \
    -v /volume1/docker/apkmirror-downloader/downloads:/home/downloader/downloads \
    apkmirror-downloader \
    whatsapp-inc/whatsapp-messenger-business -o /home/downloader/downloads \
    >> /volume1/docker/apkmirror-downloader/logs/run.log 2>&1
```

## 注意事项

0. **挂载目录权限（重要）**：容器内以 `downloader` 用户（uid=1000）运行。挂载目录必须先改属主，否则报 `Failed to create SingletonLock: Permission denied`：
   ```bash
   mkdir -p /volume1/docker/apkmirror-downloader/downloads /volume1/docker/apkmirror-downloader/pw-profile
   chown -R 1000:1000 /volume1/docker/apkmirror-downloader/downloads /volume1/docker/apkmirror-downloader/pw-profile
   ```
   （替代方案：`docker run` 加 `--user root`，镜像已内置 --no-sandbox，但下载文件会属 root）
0.5. **Singleton 残留锁**：上次运行异常中断（Ctrl+C / docker stop / 崩溃）会留下 SingletonLock，下次启动报 `profile appears to be in use by another computer`。镜像入口已内置自动清理（每次启动前删 SingletonLock/Cookie/Socket），无需手动处理；老镜像用户可手动删：
   ```bash
   rm -f /volume1/docker/apkmirror-downloader/pw-profile/Singleton*
1. **profile 持久化**：CF 通过后 cookie 存在容器内 `/home/downloader/.pw-profile`。想复用（下次过 CF 更快），加 `-v /volume1/docker/apkmirror-downloader/pw-profile:/home/downloader/.pw-profile`
2. **别频繁重试**：连续失败会触发 IP 级封锁（有头也过不了），等 15~30 分钟再试
3. **群晖型号**：需要能跑 Docker 的机型（plus 系列）；ARM 机型装不了 Google Chrome，此方案不适用
4. **内存**：Chrome 至少留 1.5GB 余量
5. **网络**：国内直连 apkmirror.com 大概率超时，需走代理（`--proxy`）。代理跑在别的机器上时，地址用该机器的局域网 IP（如 `http://192.168.31.50:7893`）；代理跑在群晖宿主机上则用 `http://host.docker.internal:7890` + `--add-host=host.docker.internal:host-gateway`
7. **Clash 自愈（可选，强烈建议）**：下载轮次间失败时自动"刷新订阅 → 逐节点测延迟 → 切换最快存活节点"。启用方法：
   - Clash(不限于 Clash Verge/mihomo) 开启「外部控制器」，监听地址改为 `0.0.0.0:9097`（默认 127.0.0.1 只有本机能访问），记住 API 密钥
   - docker run 加两个环境变量：
     ```bash
     -e CLASH_API=http://192.168.31.50:9097 \
     -e CLASH_SECRET=set-your-secret \
     ```
   - 未配置这两个变量时自愈逻辑不启用，行为与之前一致

   可选环境变量（个性化）：
   - `CLASH_GROUP`：指定要测速/切换的**分组名**。不指定时自动探测节点最多的组（可能误伤你日常用的分组！）。建议在 Clash 配置里建一个专用分组（如 `apkmirror`），然后 `-e CLASH_GROUP=apkmirror`，这样测速和切换只影响这个组，不碰你的日常代理
   - 支持子串匹配：`CLASH_GROUP=自动` 能命中 `自动选择`（多个匹配时要求精确指定）

   测速 URL 说明：URLTest 组的测速目标是**下载目标页本身**（APKMirror），这样选出的"最快节点"就是"访问 APKMirror 最快的节点"，无需配置。
6. **`_XSERVTransmkdir: ERROR` 提示无害**：Xvfb 非 root 运行的正常输出，不影响功能，忽略即可
