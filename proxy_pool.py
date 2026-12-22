"""clash-proxy-pool 对接: 端口轮换 + 失败端口黑名单 (持久化)。

用法 (与 apkmirror-downloader.py 配合):
    --proxy-pool http://clash-proxy-pool   池子访问地址 (容器名/内网地址)
    --port-map /path/to/port-map.json      端口映射表 (池子启动时生成)

行为:
    next_port()   返回下一个未失败端口 (轮换), 全部失败则返回 None
    mark_failed() 把端口加入黑名单 (持久化到 port_map 同目录的 .failed_ports.json)
    失败黑名单 6 小时过期自动解禁 (与 Clash 自愈的失败出口策略一致)
"""
import json
import os
import time


class ProxyPool:
    EXPIRY_SECONDS = 6 * 3600  # 失败黑名单 6 小时过期

    def __init__(self, pool_url: str, port_map_path: str):
        self.base = pool_url.rstrip("/")
        self.port_map_path = port_map_path
        self.ports = {}       # port -> node_name
        self.failed = {}      # port -> failure ts (持久化)

    # ---- 加载 ----
    def load(self):
        if not os.path.isfile(self.port_map_path):
            return
        try:
            with open(self.port_map_path, encoding="utf-8") as f:
                self.ports = {int(v): k for k, v in json.load(f).items()}
        except Exception as e:
            print(f"[pool] 读取 port-map 失败: {e}", flush=True)
            self.ports = {}
        # 加载失败黑名单
        bl_path = self._blacklist_path()
        try:
            with open(bl_path, encoding="utf-8") as f:
                raw = json.load(f)
            now = time.time()
            self.failed = {p: ts for p, ts in raw.items() if now - ts < self.EXPIRY_SECONDS}
            if len(self.failed) != len(raw):
                self._save_blacklist()
        except Exception:
            self.failed = {}

    def _blacklist_path(self):
        base_dir = os.path.dirname(os.path.abspath(self.port_map_path))
        return os.path.join(base_dir, ".failed_ports.json")

    def _save_blacklist(self):
        try:
            with open(self._blacklist_path(), "w", encoding="utf-8") as f:
                json.dump(self.failed, f)
        except OSError:
            pass  # 只读挂载时忽略, 黑名单退化为进程内

    # ---- 选择 ----
    def next_port(self):
        """轮换返回下一个未失败端口; 全部失败返回 None。"""
        if not self.ports:
            return None
        usable = [p for p in sorted(self.ports) if p not in self.failed]
        if not usable:
            return None
        cur = self._current_port()
        after = [p for p in usable if cur is None or p > cur]
        return (after or usable)[0]

    def node_name(self, port):
        return self.ports.get(port, f"port-{port}")

    def _current_port(self):
        """从最近一次使用的代理地址解析端口 (pool.last_port 由调用方设置)。"""
        return getattr(self, "last_port", None)

    # ---- 标记 ----
    def mark_failed(self, port: int):
        self.failed[port] = time.time()
        self._save_blacklist()
        self.last_port = port
