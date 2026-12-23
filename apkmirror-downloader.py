#!/usr/bin/env python3
"""APKMirror downloader via patchright (stealth playwright fork).

支持三种目标写法:
  1. 最终下载页 URL:  https://www.apkmirror.com/apk/<dev>/<app>/<slug>-android-apk-download/
  2. 发布页 URL:      https://www.apkmirror.com/apk/<dev>/<app>/<slug>-release/
  3. 应用 slug:       <dev>/<app>  (如 whatsapp-inc/whatsapp-messenger-business)
     -> 自动解析版本列表, 默认下载最新稳定版

用法示例:
  python3 download_apkmirror.py whatsapp-inc/whatsapp-messenger-business
  python3 download_apkmirror.py whatsapp-inc/whatsapp-messenger-business -v 2.26.48.74
  python3 download_apkmirror.py whatsapp-inc/whatsapp-messenger-business --beta
  python3 download_apkmirror.py whatsapp-inc/whatsapp-messenger-business -a arm64-v8a
  python3 download_apkmirror.py <任意上述URL或slug> -o /tmp/downloads   # 指定输出目录
"""
import argparse
import asyncio
import json
import os
import random
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# --- 自引导: 当前解释器没有 patchright 时, 自动切到项目 .venv (必要时自动创建) ---
_VENV = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".venv")

try:
    from patchright.async_api import async_playwright
except ImportError:
    if sys.executable == os.path.join(_VENV, "bin", "python3"):
        # 已经在 venv 里了还缺包, 无法继续
        raise
    _py = os.path.join(_VENV, "bin", "python3")
    if not os.path.exists(_py):
        # 找一个带 patchright 的解释器创建 venv (--system-site-packages 直接复用已装好的包)
        _candidates = []
        try:
            _out = subprocess.run(
                ["bash", "-lc", "which -a python3 2>/dev/null"],
                capture_output=True, text=True, timeout=15,
            ).stdout.split()
        except Exception:
            _out = []
        _candidates = [p for p in _out if os.path.isfile(p) and not p.startswith(_VENV)]
        _candidates += ["/usr/local/bin/python3.13", "/usr/local/bin/python3.15", "/usr/bin/python3"]
        for _c in _candidates:
            try:
                r = subprocess.run(
                    [_c, "-c", "import patchright"],
                    capture_output=True, timeout=20,
                )
            except Exception:
                continue
            if r.returncode == 0:
                print(f"[bootstrap] 用 {_c} 创建 .venv (--system-site-packages) ...", flush=True)
                subprocess.run([_c, "-m", "venv", "--system-site-packages", _VENV], check=True)
                break
        else:
            # 没有现成的, 就用当前解释器装一个干净的 venv + patchright
            print(f"[bootstrap] 未找到带 patchright 的解释器, 用 {sys.executable} 新建并安装 ...", flush=True)
            subprocess.run([sys.executable, "-m", "venv", _VENV], check=True)
            subprocess.run([_py, "-m", "pip", "-q", "install", "patchright"], check=True)
    print(f"[bootstrap] 通过 .venv 重新启动: {_py} {' '.join(sys.argv[1:])}", flush=True)
    os.execv(_py, [_py, os.path.abspath(__file__)] + sys.argv[1:])

BASE = "https://www.apkmirror.com"
PROFILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".pw-profile")

JS_VERSIONS = r"""
() => {
  const out = [];
  const push = (a) => {
    if (!a || !a.href) return;
    const href = a.href;
    if (!href.includes('-release')) return;
    out.push({text: (a.textContent || '').trim(), href: href});
  };
  const rows = document.querySelectorAll('div.appRow');
  rows.forEach(function(r) {
    const a = r.querySelector("h5 a[href*='/apk/']") || r.querySelector("a[href*='-release']");
    if (a) push(a);
  });
  if (!out.length) {
    document.querySelectorAll("a[href*='-release']").forEach(push);
  }
  return out;
}
"""

JS_MORE = r"""
() => {
  const as = Array.prototype.slice.call(document.querySelectorAll('a'));
  const more = as.find(function(a) {
    return /see more uploads|more uploads|show more|load more/i.test(a.textContent || '');
  });
  return more ? more.href : null;
}
"""

JS_VARIANTS = r"""
() => {
  const out = [];
  document.querySelectorAll("a[href*='-android-apk-download']").forEach(function(a) {
    const row = a.closest('.table-row');
    const text = ((row ? row.textContent : a.textContent) || '').trim().replace(/\s+/g, ' ').slice(0, 160);
    out.push({href: a.href, text: text});
  });
  return out;
}
"""

JS_KILL_ADS = r"""
() => {
  let removed = 0;
  // apkmirror 常见广告容器
  const sel = 'div[id^="a52evo"], div[id*="evoAd"], div[class*="adbranding"], div[class*="adsbygoogle"], iframe[src*="doubleclick"], iframe[src*="googlesyndication"], iframe[src*="adserve"], div[data-ad-status]';
  document.querySelectorAll(sel).forEach(function(e) { e.remove(); removed++; });
  // 覆盖式浮层: fixed + 高 z-index + 不含下载链接 + 有一定尺寸
  document.querySelectorAll('div, aside, section').forEach(function(e) {
    const cs = getComputedStyle(e);
    if (cs.position !== 'fixed' && cs.position !== 'absolute') return;
    if (parseInt(cs.zIndex) < 99) return;
    if (e.querySelector("a[href*='-android-apk-download']")) return;
    const txt = (e.textContent || '').toLowerCase();
    if (txt.includes('download apk')) return;
    if (e.offsetWidth >= 150 && e.offsetHeight >= 100) {
      e.remove(); removed++;
    }
  });
  return removed;
}
"""


def normalize_target(t):
    t = t.strip()
    if t.startswith("http://") or t.startswith("https://"):
        return t
    if not t.startswith("apk/"):
        t = "apk/" + t.lstrip("/")
    return f"{BASE}/{t}"


# ---- 调试日志系统: 全程事件写入文件, 失败可回放分析 ----
LOG_PATH = None
LOG_FALLBACK = None


def dbg(msg):
    """调试日志: --debug 时同时写文件; 日志文件始终记录关键事件。"""
    if LOG_PATH:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(msg + "\n")


def _writable_dir(preferred, fallback):
    """preferred 可写则返回它, 否则返回 fallback (并打印警告)。用于容忍挂载目录权限问题。"""
    for d in (preferred, fallback):
        try:
            os.makedirs(d, exist_ok=True)
            probe = os.path.join(d, ".write_test")
            with open(probe, "w") as f:
                f.write("ok")
            os.remove(probe)
            return d
        except OSError:
            continue
    return fallback  # 最后兜底: /tmp 总归可写


def setup_logging(outdir, enabled):
    global LOG_PATH
    global LOG_FALLBACK
    usable = _writable_dir(outdir, "/tmp/apkmirror-downloader")
    if usable != outdir:
        LOG_FALLBACK = usable
        print(f"[warn] 输出目录不可写(权限问题, 需 chown 1000:1000): {outdir}", flush=True)
        print(f"[warn] 日志改写到: {usable} (下载文件仍会尝试写原目录, 失败则落到 {usable})", flush=True)
    LOG_PATH = os.path.join(usable, "debug.log")
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(f"\n===== {ts} 启动 (debug={'on' if enabled else 'off'}) =====\n")


def attach_debug_listeners(ctx, page, verbose=False):
    """挂浏览器事件监听: 请求/响应/下载/弹窗/控制台错误, 全部写入 debug.log。"""
    def on_request(req):
        t = req.resource_type
        # 常规流量只记文档/脚本/下载类; verbose 才全量
        if verbose or t in ("document", "script", "xhr", "fetch"):
            dbg(f"REQ  [{t}] {req.method} {req.url[:160]}")

    def on_response(resp):
        status = resp.status
        # 只记异常状态码或主文档; verbose 才全量
        if verbose or status >= 400 or resp.request.resource_type == "document":
            loc = resp.headers.get("location", "")
            extra = f" -> {loc[:120]}" if loc else ""
            dbg(f"RESP [{resp.request.resource_type}] {status} {resp.url[:160]}{extra}")

    def on_requestfailed(req):
        dbg(f"FAIL [{req.resource_type}] {req.url[:160]} err={req.failure}")

    def on_download_started(dl):
        dbg(f"DOWNLOAD start: {dl.suggested_filename}")

    def on_download_finished(dl):
        dbg(f"DOWNLOAD done: {dl.suggested_filename}")

    def on_popup(pg):
        dbg(f"POPUP opened: {pg.url[:160]}")

    def on_console(msg):
        if msg.type in ("error", "warning"):
            dbg(f"CONSOLE {msg.type}: {msg.text[:200]}")

    def on_crash(pg):
        dbg(f"PAGE CRASHED: {pg.url[:120]}")

    ctx.on("request", on_request)
    ctx.on("response", on_response)
    ctx.on("requestfailed", on_requestfailed)
    ctx.on("download", on_download_started)
    ctx.on("downloadfinished", on_download_finished) if hasattr(ctx, "on") and "downloadfinished" in [e for e in dir(ctx) if e.startswith("on")] else None
    ctx.on("page", on_popup)
    page.on("console", on_console)
    page.on("crash", on_crash)


# 广告/追踪域名黑名单: 网络层直接掐断, 广告脚本不加载 => 浮层不会注入 => 不会吞点击
AD_BLOCK_PATTERNS = [
    "**/*doubleclick*",
    "**/*googlesyndication*",
    "**/*googleadservices*",
    "**/*adservice.google*",
    "**/*adsrvr.org*",
    "**/*adnxs.com*",
    "**/*criteo*",
    "**/*taboola*",
    "**/*outbrain*",
    "**/*revcontent*",
    "**/*mgid.com*",
    "**/*propellerads*",
    "**/*popads*",
    "**/*adroll*",
    "**/*2mdn.net*",
    "**/*amazon-adsystem*",
    "**/*ads.yahoo*",
    "**/*smartadserver*",
    "**/*pubmatic*",
    "**/*openx.net*",
    "**/*rubiconproject*",
    "**/*casalemedia*",
    "**/*sharethrough*",
    "**/*spotx*",
    "**/*teads*",
    "**/*seedtag*",
    "**/*ezoic*",
    "**/*adriver*",
    "**/*mediasource*",
    "**/*a52evo*",      # apkmirror 站内广告容器
    "**/*evoAd*",
    "**/ads.js",
    "**/adsbygoogle.js",
    "**/*prebid*",
    "**/*gampad*",
    "**/*securepubads*",
]


def classify_url(url):
    u = url.rstrip("/").lower()
    if u.endswith("-android-apk-download"):
        return "final"
    if u.endswith("-release"):
        return "release"
    return "app"


async def _human_move_to(page, box, steps=25):
    """模拟真人鼠标轨迹: 从当前鼠标位置缓动到目标 (带过冲回落 + 随机抖动)。

    Turnstile 的行为分析会检查 pointermove 事件序列的节奏/加速度,
    locator.click() 的'瞬移合成点击'没有移动轨迹, 是被识别的主因之一。
    box: 该元素的 bounding box dict {x, y, width, height}
    """
    # 目标点: 元素中心附近随机偏移 (真人不会每次都正中圆心)
    tx = box["x"] + box["width"] / 2 + random.uniform(-6, 6)
    ty = box["y"] + box["height"] / 2 + random.uniform(-6, 6)

    # 起始点: 目标附近随机方向的一个距离 (模拟鼠标从别处移过来)
    angle = random.uniform(0, 6.28)
    dist = random.uniform(180, 420)
    sx = max(2, min(tx + __import__("math").cos(angle) * dist, box["x"] + box["width"] + 500))
    sy = max(2, min(ty + __import__("math").sin(angle) * dist, box["y"] + box["height"] + 400))

    await page.mouse.move(sx, sy)
    await page.mouse.move(sx + random.uniform(-4, 4), sy + random.uniform(-4, 4))  # 起手微抖
    await asyncio.sleep(random.uniform(0.15, 0.45))

    # 缓动: 先快后慢 (easeOutQuad), 中途插入 1~2 次短暂停顿 (人手会犹豫)
    pause_at = random.randint(int(steps * 0.4), int(steps * 0.75))
    cx, cy = sx, sy
    for s in range(1, steps + 1):
        t = s / steps
        ease = 1 - (1 - t) ** 2  # easeOutQuad
        nx = sx + (tx - sx) * ease + random.uniform(-1.5, 1.5)
        ny = sy + (ty - sy) * ease + random.uniform(-1.5, 1.5)
        await page.mouse.move(nx, ny)
        cx, cy = nx, ny
        if s == pause_at:
            await asyncio.sleep(random.uniform(0.08, 0.25))  # 犹豫停顿
        await asyncio.sleep(random.uniform(0.008, 0.03))

    # 轻微过冲再回落 (真人常见)
    ox, oy = tx + (tx - cx) * 0.06 + random.uniform(-2, 2), ty + (ty - cy) * 0.06 + random.uniform(-2, 2)
    await page.mouse.move(ox, oy)
    await asyncio.sleep(random.uniform(0.05, 0.18))
    await page.mouse.move(tx, ty)
    await asyncio.sleep(random.uniform(0.1, 0.35))  # 点击前的最后停顿


async def try_click_turnstile(page):
    """If a Turnstile checkbox is rendered inside the CF challenge, click it.

    用带轨迹的人性化点击 (先移动后按下), 替代 locator.click() 的瞬移合成点击。
    """
    try:
        for frame in page.frames:
            if "challenges.cloudflare.com" in (frame.url or ""):
                box = frame.locator("input[type='checkbox'], .ctp-checkbox-label, #challenge-stage")
                if await box.count() > 0:
                    bb = await box.first.bounding_box()
                    if bb:
                        await _human_move_to(page, bb)
                        await page.mouse.down()
                        await asyncio.sleep(random.uniform(0.04, 0.12))  # 按住时长
                        await page.mouse.up()
                    else:
                        await box.first.click(timeout=3000)
                    print("[cf] clicked turnstile checkbox (human-like)", flush=True)
                    return
    except Exception:
        pass


async def wait_cf_clear(page, max_secs=300):
    """Wait until Cloudflare 'Just a moment...' challenge is gone.

    长时间卡住时周期性 reload(部分 challenge 卡死 reload 才放行)。
    """
    reloaded = 0
    for i in range(max_secs // 2):
        title = (await page.title()).lower()
        if "just a moment" in title or "请稍候" in title or "attention required" in title:
            if i % 5 == 0:
                print(f"[cf] challenge running... ({i * 2}s)", flush=True)
                dbg(f"CF challenge active ({i * 2}s) title={title[:50]}")
                await try_click_turnstile(page)
            # 卡满 60s 且没有可点击的 Turnstile 时, reload 换一次验证(最多 3 次)
            if i > 0 and i % 30 == 0 and reloaded < 3:
                reloaded += 1
                print(f"[cf] 卡住较久, 第 {reloaded} 次 reload 换验证", flush=True)
                try:
                    await page.reload(wait_until="domcontentloaded", timeout=30000)
                except Exception:
                    pass
                continue
            await page.wait_for_timeout(2000)
        else:
            # CF 通过后页面常会自动 reload, 等 load 完避免 evaluate 时 context 被销毁
            try:
                await page.wait_for_load_state("load", timeout=15000)
                await page.wait_for_timeout(800)
            except Exception:
                pass
            if i > 0:
                print(f"[cf] cleared after ~{i * 2}s", flush=True)
                dbg(f"CF cleared after ~{i * 2}s")
            dbg(f"PAGE READY: {page.url[:140]} title={(await page.title())[:60]}")
            return True
    return False


async def human_pause(lo=1.5, hi=3.5):
    """Random human-like pause between navigations (avoid rate limit)."""
    await asyncio.sleep(random.uniform(lo, hi))


async def goto_retry(page, url, retries=4, timeout=60000):
    """goto with backoff; APKMirror rate limit manifests as ERR_CONNECTION_CLOSED."""
    for attempt in range(retries):
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
            return
        except Exception as e:
            msg = str(e)
            transient = any(
                k in msg
                for k in ("ERR_CONNECTION_CLOSED", "ERR_CONNECTION_RESET", "ERR_TIMED_OUT", "ERR_NETWORK")
            )
            if attempt < retries - 1 and transient:
                wait_s = 10 * (attempt + 1) + random.uniform(0, 5)
                print(f"[net] {msg.split(' at ')[-1][:70]} 连接被断开(疑似限流), 等待 {wait_s:.0f}s 重试 {attempt + 2}/{retries}", flush=True)
                dbg(f"GOTO retry {attempt + 2}/{retries} url={url[:120]} err={msg[:120]}")
                await asyncio.sleep(wait_s)
                continue
            raise


async def eval_stable(page, script, retries=3):
    """page.evaluate with retry: CF reload can destroy the execution context."""
    for attempt in range(retries):
        try:
            return await page.evaluate(script)
        except Exception as e:
            if "Execution context was destroyed" in str(e) or "navigation" in str(e).lower():
                await page.wait_for_timeout(1500 * (attempt + 1))
                continue
            raise
    return []


def is_beta_text(text):
    return bool(re.search(r"\bbeta\b", text, re.I))


def select_version(entries, want=None, beta=False):
    """Pick an entry from version list (newest first)."""
    if want:
        w = want.strip().lower()
        for e in entries:
            if w in e["text"].lower():
                return e
        return None
    pool = [e for e in entries if is_beta_text(e["text"]) == beta]
    if pool:
        return pool[0]
    if not beta and entries:
        print("[warn] 版本列表中没有稳定版, 回退到第一条", flush=True)
        return entries[0]
    return None


async def find_version_entry(page, url, want=None, beta=False, max_pages=10, empty_retries=3):
    """Scrape app version list, following 'See more uploads...' until matched."""
    current = url
    collected = {}
    for _ in range(max_pages):
        batch = []
        # 代理/限流下可能出现"CF 过了但列表为空"的软限制页, 整页重试几次
        for attempt in range(empty_retries):
            await goto_retry(page, current)
            if not await wait_cf_clear(page):
                raise RuntimeError("Cloudflare challenge never cleared")
            batch = await eval_stable(page, JS_VERSIONS)
            if batch or collected:
                break
            # 列表为空: 抓页面特征区分"改版导致解析失效"和"还在CF挑战页/应用层软限制空壳"
            diag = await eval_stable(page, r"""
() => {
  const rows = document.querySelectorAll('div.appRow').length;
  const anyRelease = document.querySelectorAll("a[href*='-release']").length;
  const allLinks = document.links.length;
  const title = (document.title || '').slice(0, 80);
  const bodyLen = (document.body ? document.body.innerText : '').length;
  const bodyHead = (document.body ? document.body.innerText : '').slice(0, 200).replace(/\s+/g, ' ');
  return {rows, anyRelease, allLinks, title, bodyLen, bodyHead};
}""")
            t = (diag.get("title") or "").lower()
            is_cf_page = ("just a moment" in t or "请稍候" in t
                          or "attention required" in t or diag.get("bodyLen", 0) == 0)
            if is_cf_page:
                # 页面还在 CF 挑战 (放行判定与实际渲染存在时序窗口) → 继续等 CF, 不算空列表
                wait_s = 20
                print(f"[warn] 版本提取时页面仍在 CF 挑战 (title={diag.get('title')!r}), "
                      f"等待 {wait_s}s 后继续等待放行 ...", flush=True)
                dbg(f"EMPTY VERSIONS but still on CF page: {diag}")
                if not await wait_cf_clear(page, max_secs=180):
                    raise RuntimeError("Cloudflare challenge never cleared")
                # CF 真放行后再提取一次
                batch = await eval_stable(page, JS_VERSIONS)
                if batch or collected:
                    break
                continue  # 还是不行就按空列表重试流程走
            wait_s = 15 * (attempt + 1)
            print(f"[warn] 版本列表为空(应用层软限制?), 等待 {wait_s}s 后整页重试 {attempt + 2}/{empty_retries}", flush=True)
            print(f"[diag] appRow={diag.get('rows')} release链接={diag.get('anyRelease')} "
                  f"全部链接={diag.get('allLinks')} 正文={diag.get('bodyLen')}字 "
                  f"title={diag.get('title')!r}", flush=True)
            dbg(f"EMPTY VERSIONS diag: {diag}")
            await asyncio.sleep(wait_s)
        for e in batch:
            collected.setdefault(e["href"], e)
        entries = list(collected.values())
        entry = select_version(entries, want, beta)
        if entry:
            return entry, entries
        nxt = await eval_stable(page, JS_MORE)
        if not nxt or nxt == current:
            break
        current = nxt
        print(f"[*] 当前页未匹配, 翻到更多上传: {current}", flush=True)
    return None, list(collected.values())


def pick_variant(variants, arch=None):
    if not variants:
        raise RuntimeError("发布页上没有找到任何下载变体链接")
    if arch:
        for v in variants:
            if arch.lower() in v["text"].lower():
                return v
        raise RuntimeError(
            f"未找到架构变体 {arch!r}; 可选变体: " + " | ".join(v["text"][:60] for v in variants[:6])
        )
    # 默认优先 universal (单 APK 全架构), 其次 bundle
    for key in ("universal", "bundle"):
        for v in variants:
            if key in v["text"].lower():
                return v
    return variants[0]


async def save_download(dl, outdir, app_title=None):
    # 输出目录不可写时降级到日志目录 (权限问题不至于让整个下载白跑)
    dest_dir = _writable_dir(outdir, LOG_FALLBACK or "/tmp/apkmirror-downloader")
    if dest_dir != outdir:
        print(f"[warn] 输出目录不可写, 文件将保存到: {dest_dir} (稍后手动移到 {outdir})", flush=True)
    os.makedirs(dest_dir, exist_ok=True)
    orig = dl.suggested_filename or "download.apkm"
    ext = os.path.splitext(orig)[1] or ".apkm"  # .apkm / .apk / .xapk
    dest = os.path.join(dest_dir, orig)
    if app_title:
        # 去掉 h1 title 里的括号后缀 (如 "(120-480dpi) (Android 6.0+)"), 只留 "应用名 版本号"
        clean = re.sub(r'\s*\([^)]*\)', '', app_title).strip()
        safe = re.sub(r'[\\/:*?"<>|]+', "-", clean).strip()
        dest = os.path.join(dest_dir, safe + ext)
    print(f"[dl] 开始下载: {os.path.basename(dest)}", flush=True)
    await dl.save_as(dest)
    return dest


async def _auto_close_ad_page(ctx, pg):
    """广告常以新标签页弹出, 几秒后自动关闭。"""
    await pg.wait_for_timeout(3000)
    try:
        if pg not in ctx.pages or pg.url.startswith("http") and "apkmirror.com" not in pg.url:
            await pg.close()
            print("[ads] 已关闭广告标签页", flush=True)
    except Exception:
        pass


class _HelpFmt(argparse.RawDescriptionHelpFormatter):
    """加大选项列宽, 避免 '-v, --version VERSION' 这类长选项被折行。"""

    def __init__(self, prog):
        super().__init__(prog, max_help_position=36)


def check_proxy(proxy_url, timeout=15):
    """启动浏览器前验证代理可达性, 并打印出口 IP (便于排查 IP 信誉类问题)。
    返回 (是否可达, 出口 IP)。出口 IP 记入 FAILED_EXIT_HISTORY 用于失败后避开。"""
    proxy_handler = urllib.request.ProxyHandler({
        "http": proxy_url,
        "https": proxy_url,
    })
    opener = urllib.request.build_opener(proxy_handler)
    for api in ("https://api.ipify.org?format=json", "https://ipinfo.io/json"):
        try:
            with opener.open(api, timeout=timeout) as r:
                data = json.loads(r.read().decode())
            ip = data.get("ip") or "?"
            region = (data.get("region") or data.get("country") or "")
            print(f"[proxy] 出口 IP: {ip} {region}".rstrip(), flush=True)
            dbg(f"PROXY exit IP: {ip} {region} via {proxy_url}")
            record_exit_ip(ip)
            return True, ip
        except Exception as e:
            last_err = e
    print(f"[proxy] 代理不可达: {proxy_url} ({type(last_err).__name__}), 请检查代理地址/端口/Allow LAN", flush=True)
    return False, None


# ---- 失败出口历史: IP -> 节点映射 + 持久化 (跨进程/跨应用生效) ----
# 用户 profile 挂载在 NAS 上, 随 profile 一起持久化
FAILED_HISTORY_PATH = os.path.join(PROFILE, ".failed_exits.json")


def load_failed_history():
    """加载失败出口历史: {节点名: {"ip": ..., "ts": 时间戳}}。超过 6 小时的条目自动过期清除。"""
    try:
        with open(FAILED_HISTORY_PATH, encoding="utf-8") as f:
            data = json.load(f)
        now = time.time()
        alive = {k: v for k, v in data.items() if now - v.get("ts", 0) < 6 * 3600}
        if len(alive) != len(data):
            save_failed_history(alive)
        return alive
    except Exception:
        return {}


def save_failed_history(history):
    try:
        os.makedirs(os.path.dirname(FAILED_HISTORY_PATH), exist_ok=True)
        with open(FAILED_HISTORY_PATH, "w", encoding="utf-8") as f:
            json.dump(history, f, ensure_ascii=False, indent=2)
    except OSError as e:
        dbg(f"FAILED_HISTORY save failed: {e}")


def record_exit_ip(ip, node=None):
    """记录 出口IP->节点 的映射 (成功时 node=None 不记)。供失败后按 IP 反查要避开的节点。"""
    if not ip or node is None:
        return
    history = load_failed_history()
    for k, v in history.items():
        if v.get("ip") == ip:
            return  # 已有映射
    # 无映射: 暂存为纯 IP 条目, 失败时把当前节点名补上
    history[f"__ip_{ip}"] = {"ip": ip, "ts": time.time()}
    save_failed_history(history)


def mark_node_failed(node, ip=None):
    """节点下载失败: 若该节点在失败历史中有 IP 记录, 标记此节点需要避开。"""
    history = load_failed_history()
    if ip:
        for k in list(history.keys()):
            if history[k].get("ip") == ip:
                del history[k]
    history[node] = {"ip": ip or "?", "ts": time.time()}
    save_failed_history(history)
    dbg(f"FAILED_HISTORY marked node={node} ip={ip}")


def failed_nodes():
    """返回需要避开的节点名集合。"""
    return set(load_failed_history().keys())


# ---- Clash 外部控制器: 刷新订阅 / 测速 / 切换最快节点 ----
def clash_api_base():
    """从 CLASH_API 环境变量取控制器地址, 如 http://192.168.31.50:9097"""
    return os.environ.get("CLASH_API", "").rstrip("/")


def clash_headers():
    secret = os.environ.get("CLASH_SECRET", "")
    return {"Authorization": f"Bearer {secret}"} if secret else {}


def clash_refresh_providers(base, headers):
    """刷新代理提供者(订阅更新)。对每个 proxy provider 发 PUT /providers/proxies/<name>。"""
    try:
        req = urllib.request.Request(f"{base}/providers/proxies", headers=headers)
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode())
        refreshed = []
        for name, p in (data.get("providers") or {}).items():
            if name in ("default", "compatible") or p.get("vehicleType") not in ("HTTP", "File"):
                continue
            if not p.get("proxies"):
                continue
            try:
                upd = urllib.request.Request(
                    f"{base}/providers/proxies/{urllib.parse.quote(name)}",
                    headers=headers, method="PUT",
                )
                with urllib.request.urlopen(upd, timeout=60):
                    refreshed.append(name)
                    print(f"[clash] 订阅已刷新: {name} ({len(p['proxies'])} 节点)", flush=True)
            except Exception as e:
                print(f"[clash] 刷新 {name} 失败: {type(e).__name__}", flush=True)
        if not refreshed:
            print("[clash] 无可刷新订阅(可能全是静态节点)", flush=True)
        return refreshed
    except Exception as e:
        print(f"[clash] 获取 providers 失败: {type(e).__name__}: {e}", flush=True)
        return []


def clash_pick_group(base, headers, want_group=None):
    """定位要操作的代理组。want_group 指定时精确匹配; 未指定时自动探测
    (优先节点数最多的 selector/urltest 组, 兼容无 CLASH_GROUP 的老用法)。"""
    try:
        req = urllib.request.Request(f"{base}/proxies", headers=headers)
        with urllib.request.urlopen(req, timeout=15) as r:
            proxies = json.loads(r.read().decode()).get("proxies", {})
    except Exception as e:
        print(f"[clash] 获取代理组失败: {type(e).__name__}: {e}", flush=True)
        return None, None, {}

    if want_group:
        info = proxies.get(want_group)
        if not info:
            # 宽松匹配: 用户可能写的是子串 (如 CLASH_GROUP=自动 能匹配 "自动选择")
            hits = [n for n in proxies if want_group in n]
            if len(hits) == 1:
                want_group = hits[0]
                info = proxies[want_group]
                print(f"[clash] 按子串匹配到分组: {want_group}", flush=True)
            elif len(hits) > 1:
                print(f"[clash] CLASH_GROUP={want_group} 匹配到多个分组: {hits}, 请精确指定", flush=True)
                return None, None, {}
        if not info or info.get("type") not in ("Selector", "URLTest", "Fallback", "LoadBalance"):
            print(f"[clash] 分组 {want_group!r} 不存在或不可控 (type 须为 Selector/URLTest/Fallback/LoadBalance)", flush=True)
            if info:
                print(f"[clash] 实际 type: {info.get('type')}", flush=True)
            return None, None, {}
        real = [o for o in (info.get("all") or []) if o not in ("DIRECT", "REJECT", "PASS", "COMPATIBLE")]
        return want_group, info, {o: proxies.get(o, {}) for o in real}

    # 自动探测: 节点数最多的可控组 (GLOBAL 优先)
    candidates = []
    for name, info in proxies.items():
        opts = info.get("all") or []
        real = [o for o in opts if o not in ("DIRECT", "REJECT", "PASS", "COMPATIBLE")]
        if info.get("type") in ("Selector", "URLTest", "Fallback") and len(real) >= 3:
            candidates.append((name, info, real))
    if not candidates:
        print("[clash] 未找到含真实节点的代理组 (可用 CLASH_GROUP 指定)", flush=True)
        return None, None, {}
    for want in ("GLOBAL",):
        for name, info, real in candidates:
            if name == want:
                print(f"[clash] 自动选择分组: {name} (未设置 CLASH_GROUP)", flush=True)
                return name, info, {o: proxies.get(o, {}) for o in real}
    name, info, real = max(candidates, key=lambda c: len(c[2]))
    print(f"[clash] 自动选择分组: {name} (未设置 CLASH_GROUP)", flush=True)
    return name, info, {o: proxies.get(o, {}) for o in real}


def clash_retest_group(base, headers, group_name, test_url, timeout_ms=5000, avoid_nodes=None):
    """URLTest 组专用: 触发整组重新测速, 组会自动切到最快节点 (不手动 PUT, 保持自动选择)。

    avoid_nodes: 需要避开的节点集合 (此前失败出口所在节点)。
    URLTest 组无法自动"排除"节点, 变通方案: 整组重测后, 若最快节点在避开名单里,
    就对"延迟次快且未避开"的节点手动 PUT 固定 (URLTest 组也接受 PUT, 会暂停自动切换)。
    """
    q = urllib.parse.quote(group_name)
    url_q = urllib.parse.quote(test_url)
    req = urllib.request.Request(
        f"{base}/group/{q}/delay?timeout={timeout_ms}&url={url_q}", headers=headers
    )
    with urllib.request.urlopen(req, timeout=timeout_ms / 1000 + 30) as r:
        delays = json.loads(r.read().decode())
    alive = {n: d for n, d in (delays or {}).items() if d}
    ranked = sorted(alive.items(), key=lambda kv: kv[1])
    print(f"[clash] 组级测速完成: 存活 {len(alive)}/{len(delays or {})}" + (f", 前三: {ranked[:3]}" if ranked else ", 全部超时"), flush=True)
    dbg(f"CLASH group retest: alive={alive}")

    if not alive:
        return False, None

    # 避开失败出口: 若 URLTest 自动选中的最快节点在避开名单, 手动固定到第一个未避开节点
    avoid = avoid_nodes or set()
    best, best_delay = ranked[0]
    if best in avoid or (avoid and best not in avoid):
        candidate = next((n for n, d in ranked if n not in avoid), None)
        if candidate and candidate != best:
            print(f"[clash] 最快节点 {best} 在避开名单内, 改固定到 {candidate} ({dict(ranked)[candidate]}ms)", flush=True)
            body = json.dumps({"name": candidate}).encode()
            req3 = urllib.request.Request(
                f"{base}/proxies/{q}",
                data=body, headers={**headers, "Content-Type": "application/json"}, method="PUT",
            )
            with urllib.request.urlopen(req3, timeout=15):
                dbg(f"CLASH pinned (avoid): {best} -> {candidate}")
            return True, candidate

    # 读回分组当前指向 (URLTest 已自动切到最快)
    req2 = urllib.request.Request(f"{base}/proxies/{q}", headers=headers)
    with urllib.request.urlopen(req2, timeout=15) as r:
        now = json.loads(r.read().decode()).get("now")
    print(f"[clash] 分组当前节点: {now}", flush=True)
    dbg(f"CLASH group now -> {now}")
    return True, now


def clash_switch_best(base, headers, group_name, candidates, current, test_url, test_timeout=5000):
    """逐节点测延迟, 切到最快的存活节点。返回 (是否切换, 新节点名)。"""
    results = {}
    print(f"[clash] 对 {len(candidates)} 个节点测延迟 ({test_url}) ...", flush=True)
    for node in candidates:
        try:
            q = urllib.parse.quote(node)
            req = urllib.request.Request(
                f"{base}/proxies/{q}/delay?timeout={test_timeout}&url={urllib.parse.quote(test_url)}",
                headers=headers,
            )
            with urllib.request.urlopen(req, timeout=test_timeout / 1000 + 10) as r:
                results[node] = json.loads(r.read().decode()).get("delay", 99999)
        except urllib.error.HTTPError as e:
            if e.code == 504 or e.code == 408:
                results[node] = None  # 测速超时, 节点不可用
        except Exception:
            results[node] = None

    alive = {n: d for n, d in results.items() if d}
    dead = [n for n, d in results.items() if not d]
    print(f"[clash] 存活 {len(alive)}/{len(candidates)}, 失联 {len(dead)}: {', '.join(dead[:5])}{'...' if len(dead) > 5 else ''}", flush=True)
    if not alive:
        return False, current

    ranked = sorted(alive.items(), key=lambda kv: kv[1])
    best, best_delay = ranked[0]
    if best == current:
        print(f"[clash] 当前节点已是最佳: {current} ({best_delay}ms), 不切换", flush=True)
        return False, current
    try:
        body = json.dumps({"name": best}).encode()
        req = urllib.request.Request(
            f"{base}/proxies/{urllib.parse.quote(group_name)}",
            data=body, headers={**headers, "Content-Type": "application/json"}, method="PUT",
        )
        with urllib.request.urlopen(req, timeout=15):
            print(f"[clash] 已切换: {current} -> {best} ({best_delay}ms)", flush=True)
            dbg(f"CLASH switched: {current} -> {best} ({best_delay}ms)")
            return True, best
    except Exception as e:
        print(f"[clash] 切换失败: {type(e).__name__}: {e}", flush=True)
        return False, current


def try_clash_recover(test_url, avoid_nodes=None):
    """失败后的 Clash 自愈: 刷新订阅 -> 重新测速 -> 让分组指向最快节点。由 CLASH_API 环境变量启用。

    环境变量:
      CLASH_API      控制器地址 (必填, 如 http://192.168.31.50:9097)
      CLASH_SECRET   控制器密钥
      CLASH_GROUP    要测速/切换的分组名 (可选, 默认自动探测节点最多的组;
                     支持子串匹配, 如 CLASH_GROUP=自动 可命中 "自动选择")
    测速 URL:
      URLTest 组测速目标由调用方传入 (下载器场景传 APKMirror 页面, 保证
      选出的节点就是访问 APKMirror 最快的); Selector 组同理。

    avoid_nodes:
      需要避开的节点名集合 (此前失败出口所在节点)。低延迟不等于 IP 信誉好,
      CF 对某出口限流时, 重测选出的"最快"可能还是同一个被封 IP, 必须显式避开。

    URLTest 组: 整组重测; 若最快节点在避开名单则手动 PUT 固定到次快未避开节点
    Selector 组: 逐节点测延迟后手动 PUT 切到最快的未避开节点
    """
    base = clash_api_base()
    if not base:
        return False
    print("[clash] 触发 Clash 自愈: 刷新订阅 + 重新测速 + 指向最快节点 ...", flush=True)
    headers = clash_headers()
    clash_refresh_providers(base, headers)
    group, info, candidates = clash_pick_group(base, headers, os.environ.get("CLASH_GROUP"))
    if not group:
        return False
    current = info.get("now") or ""
    gtype = (info.get("type") or "").lower()

    if gtype in ("urltest", "url-test") or "urltest" in gtype:
        switched, new_node = clash_retest_group(base, headers, group, test_url, avoid_nodes=avoid_nodes)
    else:
        # Selector 组: 直接把避开名单里的节点从候选中剔除再测
        usable = [n for n in candidates if n not in (avoid_nodes or set())]
        switched, new_node = clash_switch_best(base, headers, group, usable or list(candidates.keys()), current, test_url)
    return switched or new_node != current


async def main():
    ap = argparse.ArgumentParser(
        prog="apkmirror-downloader.py",
        formatter_class=_HelpFmt,
        description="""APKMirror 下载器 (patchright, 过 Cloudflare)

target 支持三种写法:
  1. 应用 slug:       <org>/<repo>  如 whatsapp-inc/whatsapp-messenger-business -> 自动解析版本列表, 默认下载最新稳定版
  2. 发布页 URL:      以 -release 结尾      -> 自动选择 universal (无则 bundle)
  3. 最终下载页 URL:  以 -android-apk-download 结尾 -> 直接点击下载

示例:
  %(prog)s whatsapp-inc/whatsapp-messenger-business
  %(prog)s whatsapp-inc/whatsapp-messenger-business -v 2.26.48.74
  %(prog)s whatsapp-inc/whatsapp-messenger-business --beta -a arm64-v8a
  %(prog)s https://www.apkmirror.com/apk/<org>/<repo>/<slug>-release/ -o ~/Downloads
  %(prog)s whatsapp-inc/whatsapp-messenger-business --proxy http://127.0.0.1:7890
""",
    )
    ap.add_argument("target", help="最终下载页URL / 发布页URL(-release结尾) / <org>/<repo> 应用slug")
    ap.add_argument("-v", "--version", help="指定版本, 按版本列表文本匹配, 如 2.26.48.74")
    ap.add_argument("-b", "--beta", action="store_true", help="下载最新 beta 版 (默认跳过 beta 取最新稳定版)")
    ap.add_argument("-a", "--arch", help="指定架构变体, 如 arm64-v8a (默认 universal, 无 universal 则 bundle)")
    ap.add_argument("-o", "--out", default=os.getcwd(), help="输出目录 (默认: 当前目录)")
    ap.add_argument(
        "--proxy",
        help="代理地址, 支持 http/https/socks5, 如 http://127.0.0.1:7890 或 socks5://127.0.0.1:1080",
    )
    ap.add_argument(
        "--proxy-pool",
        help="代理池模式: clash-proxy-pool 的访问地址 (如 http://clash-proxy-pool), "
        "需与 PORT_MAP 一同使用。设置后每轮下载自动轮换未失败端口; 与 --proxy 二选一",
    )
    ap.add_argument(
        "--port-map",
        dest="port_map",
        help="端口映射表路径 (clash-proxy-pool 生成的 port-map.json), --proxy-pool 必需",
    )
    ap.add_argument(
        "--no-proxy-check",
        action="store_true",
        help="跳过启动前的代理可达性检测 (默认检测并打印出口 IP)",
    )
    ap.add_argument("-n", "--dry-run", action="store_true", help="只解析定位到最终下载页, 不实际下载")
    ap.add_argument(
        "--headless",
        action="store_true",
        help="无头模式运行, 不弹出浏览器窗口 (实测 APKMirror 的 CF 会拦截无头浏览器, 失败率高, 慎用)",
    )
    ap.add_argument(
        "--hidden",
        action="store_true",
        help="隐藏浏览器窗口 (窗口移到屏幕外, 本质仍是有头浏览器, CF 通过率不受影响, macOS 版 xvfb)",
    )
    ap.add_argument(
        "--debug",
        action="store_true",
        help="调试模式: 全量记录请求/响应/下载/弹窗事件到 <输出目录>/debug.log (默认只记关键事件)",
    )
    # argparse 内置的 -h/--help 帮助文案是英文的, 这里替换成中文 (必须在 parse_args 之前)
    _help_action = next(a for a in ap._actions if a.dest == "help")
    _help_action.help = "显示帮助文档并退出"
    args = ap.parse_args()

    # 调试日志: 日志文件始终存在(记关键事件), --debug 时全量记录
    setup_logging(args.out, args.debug)
    dbg(f"ARGS: {vars(args)}")

    # ---- proxy-pool 模式初始化 ----
    pool = None
    if args.proxy_pool:
        from proxy_pool import ProxyPool
        pool = ProxyPool(pool_url=args.proxy_pool.rstrip("/"), port_map_path=args.port_map)
        pool.load()
        if not pool.ports:
            print("[FAIL] 代理池没有任何可用端口 (检查 --port-map 文件)", flush=True)
            sys.exit(4)
        print(f"[pool] 已加载 {len(pool.ports)} 个端口, 失败黑名单 {len(pool.failed)} 个", flush=True)
        args.proxy = None  # pool 模式下不使用单一代理

    # 清理上次异常退出残留的 Chrome Singleton 锁 (否则报 "profile in use by another computer")
    # entrypoint.sh (Docker) 也会清, 这里兜底覆盖本地直跑场景
    for f in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        try:
            os.remove(os.path.join(PROFILE, f))
        except OSError:
            pass

    # 启动顺序: 先 Clash 组级重测(换到活节点, 并避开历史失败节点) -> 再代理预检
    # 预检失败不立即退出: 可能当前节点失效, 重测换个节点再试一次
    if args.proxy and os.environ.get("CLASH_API") and not args.no_proxy_check and not pool:
        loop = asyncio.get_event_loop()
        failed = failed_nodes()
        if failed:
            print(f"[pre] 历史失败节点(自动避开): {', '.join(sorted(failed))}", flush=True)
        print("[pre] 启动前置: Clash 组级重测 ...", flush=True)
        await loop.run_in_executor(None, lambda: try_clash_recover("https://www.apkmirror.com", avoid_nodes=failed))

    if args.proxy and not args.no_proxy_check and not pool:
        loop = asyncio.get_event_loop()
        for try_n in (1, 2):
            ok, exit_ip = await loop.run_in_executor(None, check_proxy, args.proxy)
            if ok:
                break
            if try_n == 1 and os.environ.get("CLASH_API"):
                # 第一次失败: 可能当前节点刚好失效, 再重测一次换节点后重试预检
                print("[pre] 预检失败, 再触发一次 Clash 重测换个节点 ...", flush=True)
                await loop.run_in_executor(None, lambda: try_clash_recover("https://www.apkmirror.com", avoid_nodes=failed_nodes()))
            else:
                print("[FAIL] 代理预检失败, 终止 (可用 --no-proxy-check 跳过检测)", flush=True)
                sys.exit(3)

    async with async_playwright() as p:
        # 窗口隐藏方式: --headless 是真无头(CF 拦截率高); --hidden 是"有头但窗口移到屏幕外",
        # 对 CF 来说仍是标准有头浏览器, 用户看不到窗口, 效果等同 Linux 下的 xvfb
        hidden = args.hidden
        launch_args = ["--window-size=1440,900"]
        if hidden:
            launch_args += ["--window-position=-32000,-32000"]
        # Docker/NAS 部署时通过环境变量追加参数(如 --no-sandbox)
        launch_args += [a for a in os.environ.get("CHROME_EXTRA_ARGS", "").split() if a]
        # pool 模式: 浏览器启动时先用轮换到的第一个端口; 每轮重试前再换
        if pool:
            port = pool.next_port()
            pool.last_port = port
            args.proxy = f"{pool.base}:{port}"
            print(f"[pool] 本轮代理端口: :{port} -> {pool.node_name(port)}", flush=True)
        ctx = await p.chromium.launch_persistent_context(
            user_data_dir=PROFILE,
            channel="chrome",      # real system Chrome, key for CF bypass
            headless=args.headless,  # --headless 才是真无头
            no_viewport=True,      # no viewport emulation, looks natural
            accept_downloads=True,
            args=launch_args,
            proxy={"server": args.proxy} if args.proxy else None,
        )
        if args.proxy:
            print(f"[proxy] 使用代理: {args.proxy}", flush=True)
        dbg(f"PROXY: {args.proxy}")

        # 网络层广告拦截: ctx.route 是协程, 必须 await (之前漏了导致拦截从未生效)
        blocked = {"n": 0}

        def _count_blocked(route):
            blocked["n"] += 1
            dbg(f"ADBLOCKED: {route.request.url[:140]}")
            asyncio.ensure_future(route.abort())

        for pattern in AD_BLOCK_PATTERNS:
            await ctx.route(pattern, _count_blocked)
        print(f"[ads] 已启用源头广告拦截 ({len(AD_BLOCK_PATTERNS)} 条域名规则)", flush=True)
        dbg(f"ADBLOCK: {len(AD_BLOCK_PATTERNS)} rules registered")

        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        attach_debug_listeners(ctx, page, verbose=bool(args.debug))
        dbg("LISTENERS: request/response/download/popup/console attached")
        if hidden:
            # window.moveTo 对屏幕外坐标会被浏览器钳制, 用 addInitScript 在每个页面
            # 加载前伪造 screenX/Y/screen.left/top, 防止 JS 通过窗口坐标检测
            await page.add_init_script(
                "Object.defineProperty(window.screen, 'availLeft', {get: () => 0});"
                "Object.defineProperty(window.screen, 'availTop', {get: () => 0});"
            )
            print("[hidden] 窗口已移至屏幕外运行 (效果等同 xvfb)", flush=True)
        # pool 模式: 整个流程 (含 [1]/[2] 阶段的 CF) 失败时换端口重试, 最多 POOL_ATTEMPTS 轮
        pool_attempts = int(os.environ.get("POOL_ATTEMPTS", "3"))
        for pool_attempt in range(1, pool_attempts + 1):
            if pool and pool_attempt > 1:
                nxt = pool.next_port()
                if nxt is None:
                    print(f"[pool] 所有端口都已失败, 放弃 ({pool_attempts} 轮)", flush=True)
                    break
                pool.last_port = nxt
                args.proxy = f"{pool.base}:{nxt}"
                print(f"[pool] 第 {pool_attempt}/{pool_attempts} 轮: 换代理 -> :{nxt} ({pool.node_name(nxt)})", flush=True)
            saved = None
            try:
                url = normalize_target(args.target)
                kind = classify_url(url)

                # 应用 slug -> 解析版本列表 -> 选定发布页
                if kind == "app":
                    print(f"[1] 解析应用页: {url}", flush=True)
                    entry, entries = await find_version_entry(page, url, args.version, args.beta)
                    if not entry:
                        print("[FAIL] 未匹配到版本。列表中找到的版本(前 15 条):", flush=True)
                        for e in entries[:15]:
                            print("   -", e["text"], flush=True)
                        sys.exit(2)
                    print(f"[1] 选择版本: {entry['text']}", flush=True)
                    dbg(f"VERSION picked: {entry['text']} -> {entry['href'][:120]}")
                    url = entry["href"]
                    kind = "release"

                # 发布页 -> 选定变体(bundle/universal/指定架构) -> 最终下载页
                if kind == "release":
                    print(f"[2] 解析发布页: {url}", flush=True)
                    await goto_retry(page, url)
                    if not await wait_cf_clear(page):
                        raise RuntimeError("Cloudflare challenge never cleared")
                    raw = await eval_stable(page, JS_VARIANTS)
                    seen, variants = set(), []
                    for v in raw:
                        if v["href"] not in seen:
                            seen.add(v["href"])
                            variants.append(v)
                    v = pick_variant(variants, args.arch)
                    print(f"[2] 选择变体: {v['text'][:90]}", flush=True)
                    dbg(f"VARIANT picked: {v['text'][:100]} -> {v['href'][:120]}")
                    url = v["href"]

                # 最终下载页 -> 点击下载 (带整轮重试: 每轮开头轮换代理端口 / 避开失败出口 + Clash 重测 + 代理预检)
                max_download_attempts = 3
                saved = None
                current_exit_ip = None  # 本进程当前出口 IP (预检时记录)
                for attempt in range(1, max_download_attempts + 1):
                    # 每轮开头: 避开失败出口 -> Clash 组级重测(自动切最快) -> 代理可达性+出口 IP 检查
                    if attempt > 1 or (args.proxy and os.environ.get("CLASH_API")):
                        if pool:
                            # proxy-pool 模式: 上轮失败的端口进黑名单, 换下一个未失败端口
                            # (换端口需要重启浏览器才能生效: 跳出本轮, 由外层重建 ctx)
                            if attempt > 1:
                                old_port = int(args.proxy.rsplit(":", 1)[-1])
                                pool.mark_failed(old_port)
                                nxt = pool.next_port()
                                if nxt is None:
                                    print("[pool] 所有端口都失败了, 放弃", flush=True)
                                    break
                                pool.last_port = nxt
                                args.proxy = f"{pool.base}:{nxt}"
                                print(f"[pool] 第 {attempt} 轮: 换端口 :{old_port} -> :{nxt} ({pool.node_name(nxt)})", flush=True)
                                # 端口变化需要重启浏览器, 重建 ctx
                                await ctx.close()
                                ctx = await p.chromium.launch_persistent_context(
                                    user_data_dir=PROFILE,
                                    channel="chrome",
                                    headless=args.headless,
                                    no_viewport=True,
                                    accept_downloads=True,
                                    args=launch_args,
                                    proxy={"server": args.proxy},
                                )
                                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                                if args.port_map:
                                    pass
                        elif args.proxy:
                            loop = asyncio.get_event_loop()
                            failed = failed_nodes()
                            if failed:
                                print(f"[pre] 第 {attempt} 轮前置: 避开历史失败节点 {', '.join(sorted(failed))}", flush=True)
                            if os.environ.get("CLASH_API"):
                                print(f"[pre] 第 {attempt} 轮前置: Clash 组级重测 ...", flush=True)
                                await loop.run_in_executor(
                                    None, lambda: try_clash_recover(url, avoid_nodes=failed))
                            else:
                                print(f"[pre] 第 {attempt} 轮前置: 代理预检 ...", flush=True)
                            ok, current_exit_ip = await loop.run_in_executor(None, check_proxy, args.proxy)
                            if not ok:
                                print(f"[pre] 代理不可用, 本轮跳过 (可用 --no-proxy-check 跳过检测)", flush=True)
                                if attempt < max_download_attempts:
                                    await asyncio.sleep(30)
                                    continue
                                break
                    print(f"[3] 进入最终下载页 (第 {attempt}/{max_download_attempts} 次尝试): {url}", flush=True)
                    await human_pause()
                    await goto_retry(page, url)
                    if not await wait_cf_clear(page):
                        raise RuntimeError("Cloudflare challenge never cleared")

                    # 从页头 h1.app-title 取应用名+版本 (如 "WhatsApp 2.26.48.77"), 用于重命名下载文件
                    app_title = None
                    try:
                        app_title = await eval_stable(page, r"""() => {
                            const h = document.querySelector('h1.app-title');
                            return h ? (h.getAttribute('title') || h.textContent || '').trim() : null;
                        }""")
                        app_title = (app_title or "").strip() or None
                        dbg(f"APP TITLE: {app_title}")
                    except Exception:
                        pass

                    if args.dry_run:
                        print(f"[dry-run] 解析完成, 最终下载页: {url}", flush=True)
                        return

                    btn = page.get_by_role("link", name=re.compile(r"download\s+apk", re.I)).first
                    await btn.wait_for(state="visible", timeout=60000)
                    # 清掉可能遮挡点击的广告浮层
                    try:
                        n = await eval_stable(page, JS_KILL_ADS)
                        if n:
                            print(f"[ads] 清除广告浮层 {n} 个", flush=True)
                    except Exception:
                        pass
                    print("[3] 点击下载按钮 ...", flush=True)
                    dbg("CLICK attempt")

                    # 广告可能以新标签页形式弹出, 及时关掉避免抢焦点
                    ctx.on("page", lambda pg: asyncio.ensure_future(_auto_close_ad_page(ctx, pg)))

                    async def click_and_wait():
                        async with page.expect_download(timeout=300000) as dl_info:
                            await btn.click()
                        return await dl_info.value

                    async def api_direct_download():
                        """绕过页面点击, 用浏览器上下文(共享 CF cookie)直接拉按钮链接。"""
                        href = await btn.get_attribute("href")
                        if not href:
                            return None
                        api_url = href if href.startswith("http") else f"{BASE}{href}"
                        resp = await ctx.request.get(api_url, max_redirects=10)
                        if not resp.ok:
                            dbg(f"API status={resp.status} url={api_url[:120]}")
                            print(f"[api] HTTP {resp.status}", flush=True)
                            return None
                        body = await resp.body()
                        if len(body) <= 1_000_000:  # 小于 1MB 说明不是安装包
                            print(f"[api] 响应仅 {len(body)} 字节, 非安装包", flush=True)
                            dbg(f"API body too small: {len(body)} bytes, content-type={resp.headers.get('content-type', '?')}")
                            return None
                        cd = resp.headers.get("content-disposition", "")
                        m = re.search(r'filename="?([^";]+)"?', cd)
                        name = m.group(1) if m else (os.path.basename(api_url.split("?")[0]) or "download.apkm")

                        class _FakeDl:
                            suggested_filename = name

                            async def save_as(self, p):
                                with open(p, "wb") as f:
                                    f.write(body)

                        print(f"[api] 直连下载成功 ({len(body) / 1048576:.1f} MB)", flush=True)
                        return _FakeDl()

                    # 503 监听: 点击触发的 download/?key= 接口被限流时返回 503,
                    # 前端静默放弃 => 下载事件永远不来 => 不要干等 5 分钟, 快速失败走 API 兜底
                    got_503 = {"v": False}

                    def _on_503(resp):
                        if resp.status == 503 and "/download/" in resp.url:
                            got_503["v"] = True
                            dbg(f"503 DETECTED: {resp.url[:140]}")

                    page.on("response", _on_503)

                    dl = None
                    try:
                        dl = await click_and_wait()
                    except Exception as e:
                        reason = "服务器限流(503)" if got_503["v"] else type(e).__name__
                        print(f"[!] 第 {attempt} 次点击未触发下载 ({reason}), 尝试 API 直连 ...", flush=True)
                        dbg(f"CLICK FAILED attempt={attempt} reason={reason} 503={got_503['v']}")
                        dbg(f"PAGE URL after failed click: {page.url[:140]}")
                        # 503 = 按 key 限流, 立刻重拉大概率还是 503, 等一会让限流窗口过去
                        if got_503["v"]:
                            await asyncio.sleep(20)
                        try:
                            dl = await asyncio.wait_for(api_direct_download(), timeout=180000)
                        except Exception as api_err:
                            print(f"[api] 直连下载失败: {type(api_err).__name__}", flush=True)
                            dbg(f"API FAILED: {type(api_err).__name__}: {str(api_err)[:150]}")
                    finally:
                        try:
                            page.remove_listener("response", _on_503)
                        except Exception:
                            pass

                    if dl is not None:
                        saved = await save_download(dl, args.out, app_title)
                        break

                    # 本轮彻底失败: 把当前出口 IP/节点标记为需避开, 下一轮自愈换节点
                    if pool:
                        old_port = int(args.proxy.rsplit(":", 1)[-1])
                        pool.mark_failed(old_port)
                        print(f"[mark] 已标记失败端口 :{old_port} ({pool.node_name(old_port)}) 进黑名单", flush=True)
                    failed_group = os.environ.get("CLASH_GROUP") or ""
                    current_node = None
                    if not pool and os.environ.get("CLASH_API") and failed_group:
                        try:
                            _h = clash_headers()
                            _base = clash_api_base()
                            _req = urllib.request.Request(
                                f"{_base}/proxies/{urllib.parse.quote(failed_group)}", headers=_h)
                            with urllib.request.urlopen(_req, timeout=15) as _r:
                                current_node = json.loads(_r.read().decode()).get("now")
                        except Exception:
                            pass
                        mark_node_failed(current_node or f"unknown-node({current_exit_ip or '?'})",
                                         ip=current_exit_ip)
                        print(f"[mark] 已标记失败出口: 节点={current_node or '?'} IP={current_exit_ip or '?'} (6 小时后自动解禁)", flush=True)
                        dbg(f"FAILED EXIT marked: node={current_node} ip={current_exit_ip} reason={reason if 'reason' in dir() else 'CF/other'}")

                    # 未到上限则下一轮开头自动做 Clash 重测 + 代理预检
                    if attempt < max_download_attempts:
                        wait_s = 30 * attempt
                        print(f"[retry] 第 {attempt} 轮失败, {wait_s}s 后进入下一轮 (将避开该出口并重测代理组) ...", flush=True)
                        dbg(f"ROUND {attempt} failed, retrying in {wait_s}s")
                        await asyncio.sleep(wait_s)
                    else:
                        try:
                            shot_dir = LOG_FALLBACK or "/tmp/apkmirror-downloader"
                            await page.screenshot(path=os.path.join(shot_dir, "debug_fail.png"))
                            print(f"[debug] 失败截图: {shot_dir}/debug_fail.png", flush=True)
                        except Exception:
                            pass
                        print(f"[FAIL] {max_download_attempts} 轮尝试均失败", flush=True)
                        dbg(f"ALL {max_download_attempts} rounds failed, giving up")
            except SystemExit:
                raise  # 终态错误 (如版本不匹配、代理预检失败): 不轮换, 直接退出
            except Exception as e:
                # pool 模式: 任何流程异常 (CF 卡死/连接断开/下载全败/版本列表空) 都视为
                # 该出口失败 -> 标记端口 -> 换端口重建浏览器重试
                if not pool:
                    raise
                old_port = int(args.proxy.rsplit(":", 1)[-1])
                pool.mark_failed(old_port)
                print(f"[mark] 流程失败({type(e).__name__}: {str(e)[:60]}), "
                      f"已标记端口 :{old_port} ({pool.node_name(old_port)}) 进黑名单", flush=True)
                if pool_attempt >= pool_attempts:
                    print(f"[FAIL] {pool_attempts} 个端口均失败, 放弃", flush=True)
                    raise
                # 换端口重建浏览器 (下一轮 pool_attempt)
                await ctx.close()
                nxt = pool.next_port()
                if nxt is None:
                    print("[pool] 所有端口都已失败, 放弃", flush=True)
                    raise
                pool.last_port = nxt
                args.proxy = f"{pool.base}:{nxt}"
                print(f"[pool] 换代理 -> :{nxt} ({pool.node_name(nxt)})", flush=True)
                ctx = await p.chromium.launch_persistent_context(
                    user_data_dir=PROFILE,
                    channel="chrome",
                    headless=args.headless,
                    no_viewport=True,
                    accept_downloads=True,
                    args=launch_args,
                    proxy={"server": args.proxy} if args.proxy else None,
                )
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                attach_debug_listeners(ctx, page, verbose=bool(args.debug))
                saved = None
                continue
            # pool 循环结束 (成功 break 或轮次用尽): 统一关闭浏览器
            try:
                await ctx.close()
            except Exception:
                pass

    if saved and os.path.exists(saved):
        print(f"[OK] 已保存: {saved} ({os.path.getsize(saved) / 1048576:.2f} MB)", flush=True)
    else:
        print("[FAIL] 下载失败", flush=True)
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
