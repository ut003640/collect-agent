# -*- coding: utf-8 -*-
"""collect-agent 公共模块：路径约定、环形日志、事件总线。

设计对应《通用快速定位方案》四层架构：
- 常驻层只保留"原始证据流"，不做结论性加工；
- 所有落盘走环形（单个文件封顶 + 文件数封顶），磁盘水位触发降级。
"""
import json
import os
import subprocess
import threading
import time

# 路径约定
STATE_DIR = "/var/lib/collect-agent"          # 常驻数据（root）
RING_DIR = os.path.join(STATE_DIR, "ring")    # 环形缓冲
BASELINE_DIR = os.path.join(STATE_DIR, "baseline")
BACKUP_DIR = os.path.join(STATE_DIR, "backup")
OUT_DIR = os.path.join(STATE_DIR, "out")      # 回传包输出（默认）
REC_TMP_DIR = "/var/tmp/collect-agent/record"  # 托盘录屏（用户可写，root 收走）
RUN_DIR = "/run/collect-agent"
# 用户侧配置目录：sticky 1777（同 RUN_DIR 先例）——托盘（用户进程）写配置，
# collector（root）读取。/run 是 tmpfs 不可持久，故放 STATE_DIR 下；
# 目录由 postinst 与运行时双侧 ensure。
CONF_DIR = os.path.join(STATE_DIR, "user-conf")
OUT_DIR_FILE = os.path.join(CONF_DIR, "out-dir")  # 一行路径：回传包输出目录
RECORD_ON_FLAG = os.path.join(CONF_DIR, "record-on")  # 录屏 opt-in（持久）：内容 "1"=开
# /run 是 tmpfs 不可持久（旧 record-off 重启即失效，导致每次开机自动开录屏，
# 老 GCN 卡开机即背 10fps readback），故改为持久 opt-in，默认不录。
# 语义用"内容而非存在"：collectctl（root）在 sticky 1777 目录建的文件，
# 托盘（用户进程）受 sticky 限制删不掉，只能覆写内容——双侧开关都可靠。


def recording_enabled():
    try:
        with open(RECORD_ON_FLAG) as f:
            return f.read(1) == "1"
    except OSError:
        return False


def set_recording(on):
    """写录屏 opt-in 标志。返回是否成功（调用方决定 UI 反馈）。"""
    try:
        os.makedirs(CONF_DIR, exist_ok=True)
        if on:
            with open(RECORD_ON_FLAG, "w") as f:
                f.write("1")
            try:
                os.chmod(RECORD_ON_FLAG, 0o666)  # root 建的文件托盘也要能覆写
            except OSError:
                pass
        else:
            os.remove(RECORD_ON_FLAG)
    except OSError:
        # sticky 目录下删 root 建的文件会被拒：降级清空内容（非 "1" 即关）
        try:
            open(RECORD_ON_FLAG, "w").close()
        except OSError:
            return False
    return True
STATUS_FILE = os.path.join(RUN_DIR, "status.json")
PLUG_DIR = "/etc/collect-agent/plugins.d"
LIB_DIR = "/usr/lib/collect-agent"

# 磁盘水位：低于 free_min_mb 停止录屏等高消耗项；低于 hard_min_mb 只保留文本日志
FREE_MIN_MB = 1024
HARD_MIN_MB = 256


def ensure_user_conf():
    """建用户可写配置目录（sticky 1777，幂等）。失败返回 False（STATE_DIR
    归 root 且尚不存在时，托盘无从创建——需 postinst/collector 先建）。

    chmod 必须可容忍失败：目录已由 postinst（root）建好时，托盘（用户
    进程）chmod 别人的目录被拒（EPERM）——首个实现在此折戟，托盘弹
    "无法创建配置目录"。1777 已由 root 侧设好，以实测可写为准。"""
    try:
        os.makedirs(CONF_DIR, exist_ok=True)
    except OSError:
        return False
    try:
        os.chmod(CONF_DIR, 0o1777)
    except OSError:
        pass  # EPERM：root 目录用户进程不可 chmod，可写即可用
    return os.access(CONF_DIR, os.W_OK)


def out_dir():
    """回传包输出目录：用户配置优先，未配置/无效配置回退默认 OUT_DIR。

    配置由托盘（用户）写、collector（root）读；采用前校验目录存在且非根——
    配置不可用绝不能挡采集，回退即可。
    """
    try:
        with open(OUT_DIR_FILE) as f:
            d = f.read().strip()
    except OSError:
        return OUT_DIR
    if d and d != "/" and os.path.isdir(d):
        return d
    return OUT_DIR


def set_out_dir(d):
    """写入回传目录配置（托盘侧调用）。校验不过抛 ValueError，
    配置目录建不了/写不进抛 OSError。原子写（tmp+replace）。"""
    d = (d or "").strip()
    if not d or d == "/" or not os.path.isabs(d) or not os.path.isdir(d):
        raise ValueError("无效的回传目录：%s" % d)
    if not ensure_user_conf():
        raise OSError("无法创建配置目录 %s（服务未安装？）" % CONF_DIR)
    tmp = OUT_DIR_FILE + ".tmp"
    with open(tmp, "w") as f:
        f.write(d + "\n")
    os.replace(tmp, OUT_DIR_FILE)


def free_mb(path=STATE_DIR):
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize // (1024 * 1024)


def run(cmd, timeout=30):
    """跑命令，返回 stdout 文本；失败返回错误说明而非抛异常（采集自证状态用）。"""
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=timeout, shell=isinstance(cmd, str))
        return p.stdout.decode("utf-8", "replace").rstrip()
    except Exception as e:  # noqa: BLE001 —— 采集路径必须自我降级
        return "ERR: %s" % e


class RingLog:
    """环形文本日志：单文件按行封顶后滚动，总文件数封顶，超水位直接丢弃。"""

    def __init__(self, name, max_files=8, lines_per_file=20000):
        self.path = os.path.join(RING_DIR, name)
        self.max_files = max_files
        self.max_lines = lines_per_file
        self._fh = None
        self._n = 0
        self._dropped_noted = False
        os.makedirs(RING_DIR, exist_ok=True)

    def _open(self):
        # 轮换：name.1 是最新，name.N 最老
        for i in range(self.max_files - 1, 0, -1):
            a, b = "%s.%d" % (self.path, i), "%s.%d" % (self.path, i + 1)
            if os.path.exists(a):
                os.replace(a, b)
        os.replace(self.path, self.path + ".1") if os.path.exists(self.path) else None
        self._fh = open(self.path, "a", buffering=1, encoding="utf-8", errors="replace")
        self._n = 0

    def write(self, line):
        if free_mb() < HARD_MIN_MB:
            if not self._dropped_noted:
                self._dropped_noted = True
                print("[collect-agent] 磁盘低于硬水位 %dMB，环形日志丢弃" % HARD_MIN_MB, flush=True)
            return
        self._dropped_noted = False
        if self._fh is None:
            self._open()
        self._fh.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), line))
        self._n += 1
        if self._n >= self.max_lines:
            self._fh.close()
            self._fh = None

    def close(self):
        if self._fh:
            self._fh.close()
            self._fh = None


def write_status(running, extra=None):
    d = {"running": running, "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
         "started": extra.get("started") if extra else None,
         "recording": extra.get("recording") if extra else None,
         "free_mb": free_mb()}
    if extra:
        d.update(extra)
    os.makedirs(RUN_DIR, exist_ok=True)
    try:
        # record-on/out-dir 等标志位由用户进程（托盘）写入；root 以默认 umask 建的
        # 0755 目录会让托盘 toggle 录屏时 PermissionError（PyQt 槽异常 →
        # qFatal abort，托盘消失）。sticky 1777：人人可写，root 的 status.json
        # 不可被用户改/删，幂等自愈。
        os.chmod(RUN_DIR, 0o1777)
    except OSError:
        pass
    tmp = STATUS_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f, ensure_ascii=False)
    os.replace(tmp, STATUS_FILE)


def read_status():
    try:
        with open(STATUS_FILE) as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return None


def notify(title, body):
    """发桌面通知到所有在线用户会话（本进程以 root 运行）。"""
    try:
        for d in os.listdir("/run/user"):
            if not d.isdigit():
                continue
            env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/%s/bus" % d)
            subprocess.Popen(["sudo", "-u", "#%s" % d, "notify-send", "-u", "critical",
                              "-a", "collect-agent", title, body],
                             env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:  # noqa: BLE001 —— 通知失败不影响采集
        pass


def session_started():
    """会话起始时间：monitor 首次启动写入，作为 FAULT_SINCE 默认时间窗起点。"""
    p = os.path.join(STATE_DIR, "session_start")
    try:
        with open(p) as f:
            return f.read().strip()
    except IOError:
        return None


class Watchdog(threading.Thread):
    """子进程托管的线程封装：子线程死了自动重启（采集进程自身要有 watchdog）。"""

    def __init__(self, name, fn, interval_on_death=5):
        super().__init__(name="wd-" + name, daemon=True)
        self.name = name
        self.fn = fn
        self.interval = interval_on_death

    def run(self):
        while True:
            try:
                self.fn()
            except Exception as e:  # noqa: BLE001
                print("[collect-agent] %s 崩溃：%s，%ds 后重启" % (self.name, e, self.interval),
                      flush=True)
            time.sleep(self.interval)
