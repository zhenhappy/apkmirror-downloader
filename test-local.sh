#!/bin/bash
# ============================================
# test-local.sh: 本机端到端测试 (池子 + 下载器)
# 用法: bash test-local.sh [--quick]
#   --quick: 跳过下载, 只验证到"能进入最终下载页" (约 2-5 分钟)
#   默认:    完整下载 (约 5-15 分钟, 文件落在 test-downloads/)
# ============================================
set -u
cd "$(dirname "$0")"

[ -f config/port-map.json ] || { echo "缺 config/port-map.json"; exit 2; }

EXTRA=""
[ "${1:-}" = "--quick" ] && EXTRA="-n"

docker run --rm \
    --network clash-proxy-pool-net \
    -v "$(pwd)/config:/pool:ro" \
    -v "$(pwd)/test-downloads:/home/downloader/downloads" \
    zhenhappy/apkmirror-downloader:1.4.3 \
    whatsapp-inc/whatsapp-messenger \
    --proxy-pool http://clash-proxy-pool \
    --port-map /pool/port-map.json \
    -o /home/downloader/downloads \
    $EXTRA
echo ""
echo "=== 产物: $(ls -lh test-downloads/ 2>/dev/null | grep -iE 'apkm|apk' || echo '无')"
