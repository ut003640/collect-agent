# -*- coding: utf-8 -*-
"""collect-agent 常驻监控守护进程（root）。

职责边界（v1，通用常驻层）：
- proc connector 监听进程 FORK/EXEC/EXIT：EXEC 时立刻抓 pid/cmdline/cwd/environ/ppid
  （"由谁启动 + 启动环境变量"事后采不到，必须常驻——民生银行 QT_ACCESSIBILITY=1 案例）
- 进程表定时快照（pid/ppid/uid/exe/cmdline/starttime）
- 版本/环境快照（架构、内核、dpkg、关键包 apt policy、时钟/NTP）——126/1641 条发言涉及版本
- /etc 关键目录文件基线比对（海康"陌生脚本是谁的"案例）
- NM 网络事件流（nmcli monitor）+ resolv.conf 变更
- D-Bus system bus 监控落盘（dbus-monitor --system）
- 磁盘水位降级、status.json 自证、子任务 watchdog

不做：录屏（托盘/用户会话负责）、audit（postinst 配 auditd 规则）、专项探针（插件层）。
"""
import json
import os
import socket
import struct
import time

import common
from common import (BASELINE_DIR, RingLog, Watchdog, free_mb, run,
                    session_started, write_status)

SESSION_ID = time.strftime("%Y%m%d-%H%M%S")

pev = RingLog("procevents.log")
psnap = RingLog("procsnap.log", max_files=4, lines_per_file=5000)
verlog = RingLog("versions.log", max_files=6, lines_per_file=4000)
fbase = RingLog("filebaseline.log")
netlog = RingLog("network.log")
linklog = RingLog("link.log", max_files=4, lines_per_file=5000)
dbuslog = RingLog("dbus.log", max_files=12, lines_per_file=30000)

BASELINE_DIRS = [
    "/etc/NetworkManager/dispatcher.d",
    "/etc/NetworkManager/conf.d",
    "/etc/systemd/system",
    "/etc/resolv.conf",
]

KEY_PACKAGES = [
    "network-manager", "dde-network-core", "dde-daemon", "dde-dock",
    "dde-desktop", "deepin-kwin", "uos-session", "libsecret-1-0",
    "dbus", "systemd", "linux-image", "dde-account-faces",
]


# ---------------------------------------------------------------- proc connector
CN_IDX_PROC, CN_VAL_PROC = 1, 2
PROC_CN_MCAST_LISTEN = 1
PROC_EVENT_EXEC = 0x2  # EXEC：抓新进程档案（cmdline/cwd/environ）
PROC_EVENT_EXIT = 0x5  # EXIT：记录进程退出（配合快照可还原生死时间线）

NETLINK_HEADER = struct.Struct("=IHHII")     # len, type(NLMSG_DONE=3), flags, seq, pid
CN_MSG = struct.Struct("=IIII")              # idx, val, seq, ack


def _mcast_listen_msg():
    payload = struct.pack("=I", PROC_CN_MCAST_LISTEN)
    cn = CN_MSG.pack(CN_IDX_PROC, CN_VAL_PROC, 0, 0) + struct.pack("=I", len(payload)) + payload
    nl = NETLINK_HEADER.pack(16 + len(cn), 3, 5, 0, 0)  # NLMSG_DONE=3, flags=5 (ack+dump?)
    return nl + cn


def proc_event_loop():
    """netlink proc connector：EXEC/EXIT 事件 → 立刻抓 /proc/PID 档案。需要 root。

    部分内核未编译 CONFIG_PROC_EVENTS：send 直接 ECONNREFUSED。
    此时降级为 /proc 轮询（2s 扫新 pid），证据价值等价，只损失秒级实时性。
    """
    s = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, socket.NETLINK_USERSOCK)
    s.bind((0, 0))
    try:
        s.send(_mcast_listen_msg())
    except OSError as e:
        pev.write("proc-connector 不可用(%s)，降级为 /proc 轮询" % e)
        s.close()
        proc_poll_loop()
        return
    pev.write("proc-connector LISTEN 已发送")
    buf = bytearray()
    while True:
        data = s.recv(65536)
        off = 0
        while off + 16 <= len(data):
            ln, _typ, _fl, _sq, _p = NETLINK_HEADER.unpack_from(data, off)
            if ln < 16:
                break
            body = bytes(data[off + 16:off + ln])
            # cn_msg: idx val seq ack | data_len | data；proc_event 首字段 u32 what
            if len(body) >= 21:
                what = struct.unpack_from("=I", body, 20)[0]
                if what == PROC_EVENT_EXEC:
                    # proc_event: what(4) + event union; exec: u32 pid + u32 tid
                    pid = struct.unpack_from("=I", body, 24)[0]
                    _record_exec(pid)
                elif what == PROC_EVENT_EXIT:
                    # exit: pid(4) tid(4) exit_code(4) exit_signal(4) comm(16)
                    pid = struct.unpack_from("=I", body, 24)[0]
                    code = struct.unpack_from("=i", body, 32)[0]
                    comm = body[40:56].split(b"\0")[0].decode("utf-8", "replace")
                    pev.write("EXIT pid=%d comm=%s exit_code=%d" % (pid, comm, code))
            off += ((ln + 3) // 4) * 4


def _record_exec(pid):
    try:
        exe = os.path.realpath("/proc/%d/exe" % pid)
        stat = {}
        with open("/proc/%d/status" % pid) as f:
            for ln in f:
                k, _, v = ln.partition(":")
                stat[k.strip()] = v.strip()
        cwd = os.path.realpath("/proc/%d/cwd" % pid) if os.access("/proc/%d/cwd" % pid, os.R_OK) else "?"
        cmdline = open("/proc/%d/cmdline" % pid, "rb").read().decode("utf-8", "replace").replace("\0", " ")
        env = ""
        try:
            raw = open("/proc/%d/environ" % pid, "rb").read(8192).decode("utf-8", "replace")
            keys = [kv for kv in raw.split("\0") if kv]
            env = " ".join(kv for kv in keys
                           if any(k in kv.split("=", 1)[0] for k in
                                  ("ACCESSIBILITY", "DISPLAY", "DBUS_SESSION", "XDG_SESSION",
                                   "LD_PRELOAD", "QT_", "GTK_MODULES")))
        except Exception:  # noqa: BLE001
            env = "unreadable"
        pev.write("EXEC pid=%d ppid=%s uid=%s user=%s exe=%s cwd=%s args=[%s] env=[%s]" % (
            pid, stat.get("PPid", "?"), stat.get("Uid", "?").split()[0] if "Uid" in stat else "?",
            stat.get("Name", "?"), exe, cwd, cmdline[:300], env[:300]))
    except (IOError, OSError):
        pass  # 进程转瞬即逝，正常


def proc_poll_loop():
    """/proc 轮询兜底：每 2s 扫描新 pid，对出现的进程立刻抓档案。"""
    known = set()
    while True:
        cur = {d for d in os.listdir("/proc") if d.isdigit()}
        for pid in cur - known:
            _record_exec(int(pid))
        known = cur
        time.sleep(2)


def snapshot_loop():
    """全进程表快照 + 网络连接归属快照（ss），60s 一次。"""
    while True:
        if free_mb() >= common.HARD_MIN_MB:
            for d in os.listdir("/proc"):
                if not d.isdigit():
                    continue
                try:
                    with open("/proc/%s/stat" % d) as f:
                        st = f.read()
                    ppid = st.rsplit(")", 1)[1].split()[1]
                    with open("/proc/%s/comm" % d) as f:
                        comm = f.read().strip()
                    with open("/proc/%s/cmdline" % d, "rb") as f:
                        cmd = f.read().decode("utf-8", "replace").replace("\0", " ")[:200]
                    psnap.write("pid=%s ppid=%s comm=%s cmd=[%s]" % (d, ppid, comm, cmd))
                except (IOError, OSError):
                    continue
            # 网络连接归属：哪个进程持有哪条连接（异常 MAC/连接溯源用）
            ss_out = run(["ss", "-tunp"])
            netlog.write("=== ss 连接快照 ===\n" + ss_out)
        time.sleep(60)


# ---------------------------------------------------------------- 版本快照
def version_snapshot():
    parts = {
        "arch": run(["dpkg", "--print-architecture"]),
        "uname": run(["uname", "-a"]),
        "os-release": run("grep PRETTY_NAME /etc/os-release"),
        "time": run(["timedatectl"]),
    }
    pkg = run("dpkg -l | awk '/^ii/ {print $2, $3}'")
    for p in KEY_PACKAGES:
        policy = run(["apt", "policy", p])
        for ln in policy.splitlines():
            if ln.strip():
                parts["pkg:" + p] = ln.strip()
                break
    verlog.write("=== 快照 ===\n" + json.dumps(parts, ensure_ascii=False, indent=1))
    verlog.write("dpkg -l 全量:\n" + pkg)
    with open(os.path.join(common.STATE_DIR, "last_versions.json"), "w") as f:
        json.dump(parts, f, ensure_ascii=False)


# ---------------------------------------------------------------- 文件基线
def _hash_tree():
    out = {}
    for root in BASELINE_DIRS:
        if os.path.isfile(root):
            root, sub = os.path.dirname(root), [os.path.basename(root)]
        else:
            sub = None
        if not os.path.isdir(root):
            continue
        for name in sub or os.listdir(root):
            fp = os.path.join(root, name)
            if not os.path.isfile(fp) or os.path.islink(fp):
                if os.path.islink(fp):
                    out[fp] = "link->" + os.path.realpath(fp)
                continue
            import hashlib
            h = hashlib.md5()
            try:
                with open(fp, "rb") as f:
                    for chunk in iter(lambda: f.read(65536), b""):
                        h.update(chunk)
                out[fp] = h.hexdigest()
            except IOError:
                out[fp] = "unreadable"
    return out


def baseline_snapshot():
    cur = _hash_tree()
    with open(os.path.join(BASELINE_DIR, "current.json"), "w") as f:
        json.dump(cur, f, ensure_ascii=False)
    ref_path = os.path.join(BASELINE_DIR, "reference.json")
    if os.path.exists(ref_path):
        with open(ref_path) as f:
            ref = json.load(f)
        for fp in sorted(set(ref) | set(cur)):
            if ref.get(fp) != cur.get(fp):
                fbase.write("%s: %s -> %s" % (fp, ref.get(fp, "不存在"), cur.get(fp, "已删除")))
        return True
    with open(ref_path, "w") as f:
        json.dump(cur, f, ensure_ascii=False)
    fbase.write("基准已建立：%d 个文件" % len(cur))
    return True


# ---------------------------------------------------------------- 网络事件
def network_loop():
    """nmcli monitor + resolv.conf 变更。nmcli monitor 长跑，掉线自动重连（Watchdog）。"""
    p = os.popen("nmcli monitor 2>&1")
    for ln in p:
        netlog.write(ln.rstrip())
        if free_mb() < common.HARD_MIN_MB:
            break


def resolv_watch_loop():
    last = None
    while True:
        try:
            cur = open("/etc/resolv.conf").read()
            if last is not None and cur != last:
                netlog.write("resolv.conf 变更:\n" + cur)
            last = cur
        except IOError:
            pass
        time.sleep(5)


# ---------------------------------------------------------------- 链路/rfkill
def _link_snapshot():
    """读取 rfkill + 网卡链路状态（纯 /sys 读，无子进程）。
    返回 {name: 状态行}，变化检测在调用方。无 rfkill 条目时无对应键。"""
    snap = {}
    try:
        for d in sorted(os.listdir("/sys/class/rfkill")):
            base = os.path.join("/sys/class/rfkill", d)
            try:
                name = open(os.path.join(base, "name")).read().strip()
                typ = open(os.path.join(base, "type")).read().strip()
                soft = open(os.path.join(base, "soft")).read().strip()
                hard = open(os.path.join(base, "hard")).read().strip()
                snap["rfkill/%s" % name] = "type=%s soft=%s hard=%s" % (typ, soft, hard)
            except OSError:
                pass
    except OSError:
        pass
    try:
        for d in sorted(os.listdir("/sys/class/net")):
            base = os.path.join("/sys/class/net", d)
            try:
                oper = open(os.path.join(base, "operstate")).read().strip()
                try:
                    carrier = open(os.path.join(base, "carrier")).read().strip()
                except (OSError, ValueError):  # lo 无 carrier 或 IO 错误
                    carrier = "-"
                snap["net/%s" % d] = "operstate=%s carrier=%s" % (oper, carrier)
            except OSError:
                pass
    except OSError:
        pass
    return snap


def link_loop():
    """rfkill 软/硬块 + 网卡链路状态轮询：变化才落盘。
    网卡被开关（最高频问题类型）与 USB 网卡掉线的现行抓取——
    nmcli monitor 只报 NM 层事件，rfkill/carrier 变化常在它之前或根本不报。"""
    last = _link_snapshot()
    while True:
        time.sleep(3)
        cur = _link_snapshot()
        for k in sorted(set(cur) | set(last)):
            if cur.get(k) != last.get(k):
                linklog.write("%s: %s -> %s" % (k, last.get(k, "(无)"), cur.get(k, "(消失)")))
        last = cur


# ---------------------------------------------------------------- D-Bus
def dbus_loop():
    """system bus 全量监控。dbus-monitor 输出原始流直接落环形，事后换角度重分析。"""
    import subprocess
    proc = subprocess.Popen(["dbus-monitor", "--system", "--profile"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    for ln in proc.stdout:
        dbuslog.write(ln.decode("utf-8", "replace").rstrip())
        if free_mb() < common.HARD_MIN_MB:
            proc.kill()
            break


dbus_session_rings = {}
_session_wd_started = set()


# ---------------------------------------------------------------- 托盘保活
TRAY_SUPPRESS_MAX_AGE = 300  # 用户主动退出托盘后，保活尊重 5 分钟


def _user_has_rectray(uid):
    """该 uid 是否已有托盘进程（--dir-dialog 子进程不算：那是短命弹框）。"""
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            if os.stat("/proc/%s" % pid).st_uid != uid:
                continue
            with open("/proc/%s/cmdline" % pid, "rb") as f:
                cmd = f.read()
            if b"rectray.py" in cmd and b"--dir-dialog" not in cmd:
                return True
        except (OSError, ValueError):
            continue
    return False


def _session_gui_env(uid):
    """拼装该 uid 的图形会话环境：DISPLAY/XAUTHORITY 从其会话进程 environ
    抄（root 可读 /proc/<pid>/environ），DBUS/XDG 按 /run/user 规则拼。"""
    import pwd
    pw = pwd.getpwuid(uid)
    env = {"HOME": pw.pw_dir, "USER": pw.pw_name, "LOGNAME": pw.pw_name,
           "DISPLAY": ":0", "XAUTHORITY": os.path.join(pw.pw_dir, ".Xauthority"),
           "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/%d/bus" % uid,
           "XDG_RUNTIME_DIR": "/run/user/%d" % uid,
           "LANG": "zh_CN.UTF-8"}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            if os.stat("/proc/%s" % pid).st_uid != uid:
                continue
            with open("/proc/%s/environ" % pid, "rb") as f:
                raw = dict(x.split(b"=", 1) for x in f.read().split(b"\0")
                           if b"=" in x)
            if b"DISPLAY" in raw and b"XAUTHORITY" in raw:
                env["DISPLAY"] = raw[b"DISPLAY"].decode("utf-8", "replace")
                env["XAUTHORITY"] = raw[b"XAUTHORITY"].decode("utf-8", "replace")
                break
        except (OSError, ValueError):
            continue
    return env


def tray_keepalive_loop():
    """托盘保活（机制兑底）：会话内托盘意外死亡（C++ 层 abort/kill，
    _safe_slot 拦不住）→ 以该用户身份自动拉起；用户主动退出（托盘
    aboutToQuit 写 suppress）5 分钟内尊重。单实例由托盘自身 kill 旧实例
    逻辑保证：保活与 autostart 双启竞态时后启者杀先启者，单实例收敛。
    startdde 不可依赖：孤儿 ffmpeg 会误导其 autostart 存活检查不重启
    （14:34 实证）。首见会话立即有资格：服务重启后已死托盘马上补位。"""
    import time
    while True:
        try:
            for d in os.listdir("/run/user"):
                if not d.isdigit() or not os.path.exists("/run/user/%s/bus" % d):
                    continue
                uid = int(d)
                sup = "/run/user/%s/collect-agent-tray-suppress" % uid
                try:
                    if time.time() - os.stat(sup).st_mtime < TRAY_SUPPRESS_MAX_AGE:
                        continue  # 用户刚主动退出，尊重
                except OSError:
                    pass
                if _user_has_rectray(uid):
                    continue
                env = _session_gui_env(uid)
                if os.fork() == 0:  # 子：降权 exec 托盘；失败即死不留杂
                    try:
                        import pwd
                        pw = pwd.getpwuid(uid)
                        os.setgroups([])
                        os.setgid(pw.pw_gid)
                        os.setuid(uid)
                        os.chdir(pw.pw_dir)
                        os.execve("/usr/bin/python3",
                                  ["python3", "/usr/lib/collect-agent/rectray.py"], env)
                    except Exception:  # noqa: BLE001
                        os._exit(1)
                # 父不 wait：托盘 exec 后独立运行，init 收养
        except Exception:
            pass  # 保活自身绝不能拖垮守护进程（Watchdog 另有兑底）
        time.sleep(15)


def dbus_session_loop(uid):
    """指定用户 session bus 监控（民生银行案核心证据在 session bus：
    dde-dock :1.54 连接、AT-SPI 枚举，system bus 看不到）。
    session bus 默认策略只允许属主连接——以该 uid 身份运行 dbus-monitor。"""
    import subprocess
    bus = "/run/user/%s/bus" % uid
    env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS="unix:path=%s" % bus)

    def _demote():
        os.setgroups([])
        os.setgid(int(uid))
        os.setuid(int(uid))

    ring = dbus_session_rings.setdefault(
        uid, RingLog("dbus-session-%s.log" % uid, max_files=12, lines_per_file=30000))
    ring.write("session bus monitor 启动 uid=%s" % uid)
    proc = subprocess.Popen(["dbus-monitor", "--session", "--profile"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            env=env, preexec_fn=_demote)
    for ln in proc.stdout:
        txt = ln.decode("utf-8", "replace").rstrip()
        # 高频低价值事件过滤：鼠标移动每次一条会灌爆环形缓冲；
        # 点击/按键/滚轮等输入注入证据全部保留（民生银行 AT-SPI 观测层）
        if "CursorMove" in txt:
            continue
        ring.write(txt)
        if free_mb() < common.HARD_MIN_MB:
            proc.kill()
            break


def dbus_session_supervisor():
    """每 15s 扫描 /run/user/*/bus：新登录用户自动起 session bus 监控线程。"""
    import time
    while True:
        for d in os.listdir("/run/user"):
            if d.isdigit() and d not in _session_wd_started \
                    and os.path.exists("/run/user/%s/bus" % d):
                _session_wd_started.add(d)
                uid = d
                Watchdog("dbus-session-%s" % uid,
                         lambda u=uid: dbus_session_loop(u), 10).start()
        time.sleep(15)


# ---------------------------------------------------------------- 主流程
def main():
    os.makedirs(common.STATE_DIR, exist_ok=True)
    os.makedirs(common.RING_DIR, exist_ok=True)
    os.makedirs(BASELINE_DIR, exist_ok=True)
    os.makedirs(common.OUT_DIR, exist_ok=True)
    common.ensure_user_conf()  # root 常驻侧保底建用户配置目录（postinst 已建，幂等）
    # 服务重启即重新监控：清全部“托盘主动退出”留痕，托盘随保活在 15s 内回巢。
    # 语义：重启服务 = 重新开始一轮监控，采集入口（托盘）必须在场。
    for d in os.listdir("/run/user"):
        if d.isdigit():
            try:
                os.remove("/run/user/%s/collect-agent-tray-suppress" % d)
            except OSError:
                pass
    # 每次守护进程启动都是一个新故障会话：无条件重写时间窗起点。
    # （不能只在文件缺失时写——/var/lib 持久目录会让旧会话时间一直保留，
    # 重启后 FAULT_SINCE 停留在首次安装时刻，回传包时间窗就错了）
    with open(os.path.join(common.STATE_DIR, "session_start"), "w") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S"))
    pev.write("=== collect-agent 会话开始 %s ===" % SESSION_ID)
    version_snapshot()
    baseline_snapshot()
    common.notify("collect-agent 已开始监控",
                  "本机调试与采集已开启。复现问题后：右键托盘图标 → 退出并收集回传包")

    Watchdog("proc-connector", proc_event_loop).start()
    Watchdog("proc-snapshot", snapshot_loop, 10).start()
    Watchdog("network", network_loop, 10).start()
    Watchdog("link", link_loop, 10).start()
    Watchdog("resolv", resolv_watch_loop, 10).start()
    Watchdog("dbus", dbus_loop, 10).start()
    Watchdog("dbus-session-supervisor", dbus_session_supervisor, 10).start()
    Watchdog("tray-keepalive", tray_keepalive_loop, 10).start()

    last_ver = time.time()
    last_base = time.time()
    plugins = _load_plugins()
    for fn in plugins:
        run(["/bin/sh", fn, "start"], timeout=5)

    while True:
        time.sleep(5)
        now = time.time()
        if now - last_ver >= 1800:   # 30 分钟版本快照
            version_snapshot()
            last_ver = now
        if now - last_base >= 600:   # 10 分钟文件基线比对
            baseline_snapshot()
            last_base = now
        write_status(True, {"started": session_started(), "session": SESSION_ID,
                            "recording": _recording_state(),
                            "plugins": plugins})


def _recording_state():
    d = common.REC_TMP_DIR
    try:
        segs = [f for f in os.listdir(d) if f.endswith((".mkv", ".mp4"))]
        return {"segments": len(segs), "dir": d}
    except OSError:
        return {"segments": 0, "dir": d}


def _load_plugins():
    """插件通道：/etc/collect-agent/plugins.d/ 下每个 .sh 在会话开始时以 start 参数执行，
    停止采集时以 dump 参数执行（collector 负责）。start/dump 约定见 README。"""
    if not os.path.isdir(common.PLUG_DIR):
        return []
    return [os.path.join(common.PLUG_DIR, f) for f in sorted(os.listdir(common.PLUG_DIR))
            if f.endswith((".sh", ".py")) and not f.startswith(".")]


if __name__ == "__main__":
    main()
