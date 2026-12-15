#!/bin/bash
# Xvfb 虚拟显示器 + Chrome 有头模式 (对 CF 来说是标准有头浏览器)
# 所有参数透传给 apkmirror-downloader.py
set -e

export DISPLAY=:99
XVFB_PID=""
CHROME_PID=""

cleanup() {
    [ -n "$CHROME_PID" ] && kill "$CHROME_PID" 2>/dev/null
    [ -n "$XVFB_PID" ] && kill "$XVFB_PID" 2>/dev/null
}
trap cleanup EXIT

# 启动虚拟显示器: 1440x900x24 与脚本窗口尺寸一致
Xvfb :99 -screen 0 1440x900x24 -nolisten tcp &
XVFB_PID=$!
sleep 1

# Chrome 异常退出(Ctrl+C/docker stop/崩溃)会留下 Singleton 锁; 容器每次主机名都不同,
# 残留锁会让下次启动报 "profile appears to be in use by another computer" 而失败
rm -f /home/downloader/.pw-profile/SingletonLock \
      /home/downloader/.pw-profile/SingletonCookie \
      /home/downloader/.pw-profile/SingletonSocket 2>/dev/null || true

# 直接透传所有参数 (引号保留: "$@")
exec python3 apkmirror-downloader.py "$@" &
CHROME_PID=$!
wait "$CHROME_PID"
