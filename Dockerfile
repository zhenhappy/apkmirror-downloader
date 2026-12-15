# 群晖 NAS 镜像: Xvfb 虚拟显示器 + Chrome + patchright
# 用法见同目录 deploy-synology.md
FROM python:3.13-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1

# Chrome 依赖 + Xvfb + 字体(中文字体防止页面乱码影响解析)
RUN apt-get update && apt-get install -y --no-install-recommends \
        wget gnupg xvfb xauth ca-certificates fonts-liberation fonts-noto-color-emoji \
        libnss3 libnspr4 libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 \
        libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 \
        libgbm1 libasound2 libpango-1.0-0 libcairo2 libatspi2.0-0 \
        libx11-6 libxcb1 libxext6 libxi6 libxtst6 libxshmfence1 \
    && rm -rf /var/lib/apt/lists/*

# Google Chrome 稳定版 (channel=chrome 需要)
RUN wget -qO- https://dl.google.com/linux/linux_signing_key.pub | gpg --dearmor -o /usr/share/keyrings/google.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/google.gpg] https://dl.google.com/linux/chrome/deb/ stable main" > /etc/apt/sources.list.d/google-chrome.list \
    && apt-get update && apt-get install -y --no-install-recommends google-chrome-stable \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir patchright

# 非root用户运行 (root 下 Chrome 需要 --no-sandbox, 用普通用户更安全)
RUN useradd -m downloader
USER downloader
WORKDIR /home/downloader

# patchright 无需额外安装浏览器(用系统 Chrome), 但依赖目录权限
COPY --chown=downloader:downloader apkmirror-downloader.py /home/downloader/
COPY --chown=downloader:downloader entrypoint.sh /home/downloader/
RUN chmod +x entrypoint.sh

ENV CHROME_EXTRA_ARGS="--no-sandbox --disable-dev-shm-usage"

ENTRYPOINT ["./entrypoint.sh"]
