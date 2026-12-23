#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""collect-agent 托盘（用户会话，PyQt5）。

- 托盘图标常驻；右键菜单：状态 / 收集并回传日志（不停采集不退出）/
  退出并收集回传包 / 录屏开关 / 打开回传目录 / 设置回传目录 / 退出托盘
- 录屏环形缓冲：默认关闭（持久 opt-in，CONF_DIR/record-on），开启后 ffmpeg
  x11grab 低档位分段落盘（单屏区域 5fps，nice 19 让路桌面），只保留最近 N 段；停止采集时全部保留
- 停止动作走 pkexec collectctl stop（root），托盘自身不持 root
- 兜底：托盘死了不影响采集（守护进程独立），CLI `collectctl stop` 永远可用
"""
import functools
import os
import re
import subprocess
import sys
import time
import traceback

sys.path.insert(0, "/usr/lib/collect-agent")
import common  # noqa: E402

from PyQt5.QtCore import QProcess, QProcessEnvironment, QTimer  # noqa: E402
from PyQt5.QtDBus import QDBusConnection, QDBusInterface, QDBusMessage  # noqa: E402
from PyQt5.QtGui import QColor, QIcon, QPainter  # noqa: E402
from PyQt5.QtWidgets import QAction, QFileDialog, QMenu, QSystemTrayIcon  # noqa: E402

POLKIT_ACTION = "cn.deepin.collect-agent.collect"  # conf/collect-agent.policy
# DDE 会话锁屏状态（com.deepin.SessionManager.Locked，deepin/UOS 会话常驻接口）。
# 读不到（服务未起/接口变更）时返回 None，机制自动降级为不干预
LOCK_SERVICE = "com.deepin.SessionManager"
LOCK_PATH = "/com/deepin/SessionManager"

SEG_SECONDS = 60
KEEP_SEGMENTS = 30  # 环形保留 30 分钟；停止采集后片段全部保留进回传包
# 录屏降载：x11grab 逐帧 readback 是老显卡（GCN1.0+amdgpu）压力主源之一，
# 12-22 两次黑屏时录屏+debug 日志风暴同开。取帧率减半 + 抓取区域限制到
# 单屏尺寸（多屏拼接不整屏抓）+ 显式 ultrafast/线程上限，GPU 压力只降不升。
REC_FPS = 5
REC_MAX_W, REC_MAX_H = 1920, 1080  # 抓取上限：单屏尺寸
REC_SCALE_W = 1280                 # 超过则等比缩到该宽度再编码
CRASH_LOG = "/var/tmp/collect-agent/tray-crash.log"
SUPPRESS_NAME = "collect-agent-tray-suppress"  # 托盘主动退出留痕（保活守护尊重）
TRAY_SUPPRESS_MAX_AGE = 300  # 主动退出后保活尊重 5 分钟，超时自动恢复托盘


def _log_crash(where, err):
    """异常落盘留痕：pkexec/用户会话环境 stderr 无人看，文件才是可查证据。"""
    try:
        os.makedirs(os.path.dirname(CRASH_LOG), exist_ok=True)
        with open(CRASH_LOG, "a") as f:
            f.write("%s [%s]\n%s\n%s\n" % (time.strftime("%F %T"), where, err, "-" * 40))
    except Exception:  # noqa: BLE001 —— 留痕失败也不能再抛
        pass


def _safe_slot(fn):
    """Qt 槽兜底（机制化：托盘绝不因单个异常退出）。

    PyQt5 对槽内未捕获异常的处理是 qFatal 直接 abort 进程（PyQt 5.11
    实证：退出码 134 SIGABRT）——表现为“点菜单项托盘静默消失”。
    签名约定：wrap 只把实例传给原槽，其余参数（QAction triggered 的
    checked 等）一律丢弃。上一版 wrap(*args, **kwargs) 让 PyQt 认为槽
    可接受信号全部参数，发射时多传一个 checked 导致 TypeError。
    """
    @functools.wraps(fn)
    def wrap(self, *ignored_args, **ignored_kwargs):
        try:
            return fn(self)
        except Exception:
            err = traceback.format_exc()
            _log_crash(getattr(fn, "__name__", "slot"), err)
            print("[rectray] %s 异常已忽略（详情 %s）:\n%s"
                  % (fn.__name__, CRASH_LOG, err), file=sys.stderr, flush=True)
            try:
                if isinstance(self, Tray):
                    self.tray.showMessage(
                        "collect-agent",
                        "托盘内部错误已忽略（不影响采集），详情见 %s" % CRASH_LOG,
                        QSystemTrayIcon.Warning, 5000)
            except Exception:  # noqa: BLE001
                pass
    return wrap


def _kill_orphan_recorders():
    """收权：托盘意外死亡后其 ffmpeg 成孤儿继续写段（14:34 实证：pid 9284
    孤儿录屏且误导 startdde 的 autostart 存活检查不重启托盘）。新托盘启动
    先杀旧 ffmpeg，随后 _tick 按录屏开关自然补位新实例，防双写同目录。"""
    subprocess.run(["pkill", "-f", "ffmpeg.*collect-agent/record"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _write_tray_suppress():
    """托盘主动退出留痕：保活守护见此标志 5 分钟内不拉起（意外死亡无此
    文件 → 自动复活）。放 /run/user/<uid>（tmpfs），会话结束自动消失。"""
    try:
        open(os.path.join("/run/user/%s" % os.getuid(), SUPPRESS_NAME), "w").close()
    except OSError:
        pass


def _run_dir_dialog():
    """短命子进程模式（rectray.py --dir-dialog <起始目录>）：Qt 内置目录
    对话框，选中路径打到 stdout 后立即退出。

    隔离层机制：DDE 平台主题会绕过 DontUseNativeDialog 强制走 dde-file-dialog
    进程外对话框（实测 journal：宿主被 bypass + owner 竞态警告），其与宿主的
    DBus 时序竞态偶发进程级 abort（_safe_slot 拦不住，14:34 实证：选完目录
    托盘消失，无 Python 异常、无 coredump）。弹框放本短命进程，托盘与对话框
    崩溃解耦；QT_QPA_PLATFORMTHEME=generic（父进程注入）实测绕过 DDE 进程外
    对话框，牺牲观感换稳定。"""
    from PyQt5.QtWidgets import QApplication, QFileDialog
    start_dir = sys.argv[2] if len(sys.argv) > 2 else os.path.expanduser("~")
    app = QApplication(["collect-agent-dir-dialog"])
    d = QFileDialog.getExistingDirectory(
        None, "选择回传包输出目录", start_dir,
        options=QFileDialog.ShowDirsOnly | QFileDialog.DontUseNativeDialog)
    del app  # QApplication 生命周期须覆盖 exec；显式引用防 GC
    if d and os.path.isdir(d):
        sys.stdout.write(d + "\n")
        sys.stdout.flush()


def _icon():
    from PyQt5.QtGui import QPixmap
    pm = QPixmap(24, 24)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    p.setBrush(QColor(0, 120, 215))
    p.setPen(QColor(255, 255, 255))
    p.drawEllipse(2, 2, 20, 20)
    p.setPen(QColor(255, 255, 255))
    p.drawText(pm.rect(), 0x84, "C")  # AlignCenter
    p.end()
    return QIcon(pm)


def _grab_geometry():
    """录屏抓取区域：主屏优先（xrandr primary），无 primary 从 (0,0) 起，
    上限单屏尺寸（REC_MAX_W/H）。探测失败回退 1280x720 旧行为。

    双屏拼接（如 3840x1080）下抓整个 X screen 会让 X server 的逐帧
    readback 翻倍——老 GCN 卡上这正是压垮图形栈的路径之一，故限制到
    单屏面积，压显卡不升反降。
    """
    w, h, x, y = 1280, 720, 0, 0
    try:
        out = subprocess.run(["xdpyinfo"], capture_output=True, text=True,
                             timeout=2).stdout
        m = re.search(r"dimensions:\s+(\d+)x(\d+)", out)
        if not m:
            return w, h, x, y
        w = min(int(m.group(1)), REC_MAX_W)
        h = min(int(m.group(2)), REC_MAX_H)
        xr = subprocess.run(["xrandr", "--query"], capture_output=True,
                            text=True, timeout=2).stdout
        mp = re.search(r"connected primary\s+(\d+)x(\d+)\+(\d+)\+(\d+)", xr)
        if mp:  # 主屏起点：双屏副屏在左时 (0,0) 会录错屏
            w = min(int(mp.group(1)), REC_MAX_W)
            h = min(int(mp.group(2)), REC_MAX_H)
            x, y = int(mp.group(3)), int(mp.group(4))
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return w, h, x, y


def _dbus_bool(v):
    """QDBus 回参里的 bool 可能是原生 bool/QVariant/字符串，统一解出三态。"""
    if hasattr(v, "value"):
        try:
            v = v.value()
        except Exception:
            return None
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.lower() == "true"
    return None


def _screen_locked():
    """读 DDE 会话锁屏状态：True/False；会话服务不可用/接口变更 → None（不干预）。

    ── 为什么锁屏要暂停录屏（内核死机根因判断落进机制，2026-12-23 分析）──
    12-23 16:28:27 power 守护触发 Lock Screen，dde-lock 全屏窗口进入 kwin
    合成器，8 秒后（16:28:35）整机日志戛然而止——GCN1.0 老卡 + amdgpu 实验
    驱动在“锁屏全屏合成切换”这条最脆弱的图形路径上被 x11grab 持续
    readback（10fps，每次一次 GPU blit 往返）压穿，ring hang 整机死锁。
    12-22 两次 crash（Xorg 日志 726s 后长时间静默）同为离开→锁屏时段。
    共同模式：人离开→锁屏→死机→回来只看到“黑屏”。
    锁屏画面本身取证价值低（全屏锁屏图），而风险窗口最大——故锁屏即停
    ffmpeg，解锁自动恢复；信号驱动零延迟，tick 轮询兑底。
    """
    try:
        iface = QDBusInterface(LOCK_SERVICE, LOCK_PATH,
                               "org.freedesktop.DBus.Properties",
                               QDBusConnection.sessionBus())
        iface.setTimeout(2000)  # X/会话假死时不拖垮托盘事件循环
        reply = iface.call("Get", LOCK_SERVICE, "Locked")
        if reply.type() != QDBusMessage.ReplyMessage:
            return None
        return _dbus_bool(reply.arguments()[0] if reply.arguments() else None)
    except Exception:
        return None


class Recorder:
    """ffmpeg x11grab 环形录屏。DISPLAY 缺失/ffmpeg 失败 → 自降级，不拖垮托盘。"""

    def __init__(self):
        self.proc = None
        self.display = os.environ.get("DISPLAY", ":0")

    def start(self):
        if self.proc:
            return
        os.makedirs(common.REC_TMP_DIR, exist_ok=True)
        try:
            os.chmod(common.REC_TMP_DIR, 0o1777)  # root 建目录，用户进程写
        except OSError:
            pass
        seg = os.path.join(common.REC_TMP_DIR, "rec-%Y%m%d-%H%M%S.mkv")
        gw, gh, gx, gy = _grab_geometry()
        src = "%s+%d,%d" % (self.display, gx, gy)
        # nice 19 + ionice idle：录屏是背景取证，调度/IO 一律让路桌面。
        # 未指定编码器时 ffmpeg 默认 libx264 medium + threads=auto 抢满核，
        # 这里显式 ultrafast + 双线程压 CPU；-vf scale 在抓取超宽时降编码量。
        args = ["nice", "-n", "19", "ionice", "-c", "3", "ffmpeg", "-y",
                "-f", "x11grab", "-framerate", str(REC_FPS),
                "-video_size", "%dx%d" % (gw, gh), "-i", src]
        if gw > REC_SCALE_W:
            args += ["-vf", "scale=%d:-2" % REC_SCALE_W]
        args += ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "26",
                 "-threads", "2",
                 "-force_key_frames", "expr:gte(t,n_forced*%d)" % SEG_SECONDS,
                 "-f", "segment", "-segment_time", str(SEG_SECONDS),
                 "-segment_format", "matroska", "-strftime", "1", seg]
        try:
            self.proc = subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            # 类契约“自降级，不拖垮托盘”：ffmpeg 缺失/无法执行只放弃录屏，
            # 此前裸 Popen 会 FileNotFoundError 逃逸 → PyQt abort 托盘消失
            self.proc = None
            _log_crash("recorder-start", "ffmpeg 启动失败：%s\n录屏已降级关闭" % e)

    def stop(self):
        if self.proc:
            self.proc.terminate()
            self.proc = None

    def trim(self):
        """环形裁剪：只留最近 KEEP_SEGMENTS 段。"""
        try:
            segs = sorted(f for f in os.listdir(common.REC_TMP_DIR) if f.endswith(".mkv"))
            for f in segs[:-KEEP_SEGMENTS]:
                os.remove(os.path.join(common.REC_TMP_DIR, f))
        except OSError:
            pass


def _ring_stats():
    """环形日志目录实时体量（MB）+ 文件数：菜单自证“正在采集”。"""
    total, files = 0, 0
    try:
        for root, _dirs, fs in os.walk(common.RING_DIR):
            for f in fs:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                    files += 1
                except OSError:
                    pass
    except OSError:
        pass
    return total // (1024 * 1024), files


class Tray:
    def __init__(self):
        self.app_args = ["collect-agent-tray"]
        from PyQt5.QtWidgets import QApplication
        self.qapp = QApplication(self.app_args)
        self.tray = QSystemTrayIcon(_icon())
        self.menu = QMenu()
        self.head_action = None        # 状态行（_tick 每 30s 刷新）
        self.rec_action = None          # _build_menu 前置兜底
        self._collect_proc = None       # 进行中的 pkexec 采集进程
        self._collect_timer = None
        self._collect_quit_on_done = True  # 本次收集完成后是否退出托盘
        self.exit_collect_action = None  # 收集类菜单项：收集期间禁用，完成恢复
        self.collect_action = None
        self.quit_action = None
        self._dir_proc = None           # 目录对话框子进程（QProcess，见 _set_out_dir）
        self.recorder = Recorder()
        # 录屏持久 opt-in：CONF_DIR/record-on 内容 "1" 才录（重启不丢失）。
        # 旧 record-off（/run tmpfs）不再使用：tmpfs 重启即失效导致每次
        # 开机自动开录屏，老显卡开机即背 readback 压力
        self.recording_on = common.recording_enabled()
        self._lock_paused = False   # 锁屏导致的临时暂停（recording_on 意愿不变）
        self._watch_lock()          # 锁屏暂停录屏（信号驱动 + tick 轮询兑底）
        self._build_menu()              # 菜单一次性构建；运行期只改 QAction 文本
        self.tray.setContextMenu(self.menu)
        self.tray.setToolTip("collect-agent：问题复现后右键 → 收集并回传日志 / 退出并收集回传包")
        self.tray.show()
        self.timer = QTimer()
        self.timer.timeout.connect(self._tick)
        self.timer.start(30000)
        self._tick()

    def _head_text(self):
        """菜单头部状态行：守护进程状态 + 环形日志实时体量（肉眼可见“正在采集”）。"""
        if self._collect_proc is not None and self._collect_proc.poll() is None:
            return "正在收集回传包…（如弹出认证框请输入密码）"
        st = common.read_status()
        if not st:
            return "守护进程未运行（未采集）"
        mb, n = _ring_stats()
        return "运行中（自 %s，已采集 %d MB / %d 个日志）" % (st.get("started", "?"), mb, n)

    def _build_menu(self):
        self.menu.clear()
        # QAction 必须挂 parent：无 parent 的局部 QAction 会被 Python GC 析构，
        # 菜单条目随之消失（此前“菜单只剩录屏/点击即退”的总根因）
        head = QAction(self._head_text(), self.menu)
        head.setEnabled(False)
        self.menu.addAction(head)
        self.head_action = head
        self.rec_action = QAction("录屏：开" if self.recording_on else "录屏：关", self.menu)
        self.rec_action.triggered.connect(self._toggle_record)
        self.menu.addAction(self.rec_action)
        collect_now = QAction("收集并回传日志", self.menu)
        collect_now.triggered.connect(self._collect_now)
        self.menu.addAction(collect_now)
        self.collect_action = collect_now
        exit_collect = QAction("退出并收集回传包…", self.menu)
        exit_collect.triggered.connect(self._exit_collect)
        self.menu.addAction(exit_collect)
        self.exit_collect_action = exit_collect
        open_out = QAction("打开回传目录", self.menu)
        open_out.triggered.connect(self._open_out_dir)
        self.menu.addAction(open_out)
        set_out = QAction("设置回传目录…", self.menu)
        set_out.triggered.connect(self._set_out_dir)
        self.menu.addAction(set_out)
        quit_ = QAction("仅退出托盘（不采集）", self.menu)
        quit_.triggered.connect(self.qapp.quit)
        self.menu.addAction(quit_)
        self.quit_action = quit_

    def _begin_collect_ui(self):
        """收集期间禁用全部收集/退出类菜单项：机制防双收并发，也机械性
        关闭“收集未完托盘先退”竞态（8c884ed 的根治），并立即刷新状态行。"""
        if self.collect_action:
            self.collect_action.setText("正在收集回传包…")
            self.collect_action.setEnabled(False)
        if self.exit_collect_action:
            self.exit_collect_action.setEnabled(False)
        if self.quit_action:
            self.quit_action.setEnabled(False)
        if self.head_action:
            self.head_action.setText(self._head_text())

    def _restore_collect_ui(self):
        """收集结束（成功/失败/超时）恢复菜单原样。"""
        if self.collect_action:
            self.collect_action.setText("收集并回传日志")
            self.collect_action.setEnabled(True)
        if self.exit_collect_action:
            self.exit_collect_action.setEnabled(True)
        if self.quit_action:
            self.quit_action.setEnabled(True)
        if self.head_action:
            self.head_action.setText(self._head_text())

    def _watch_lock(self):
        """订阅锁屏状态变化：Locked 属性变化 → PropertiesChanged 信号，
        锁屏瞬间（kwin 全屏合成切换，8s 内高危窗口）零延迟停 ffmpeg。
        连不上服务也无妨：tick 轮询 _screen_locked() 兑底。"""
        try:
            QDBusConnection.sessionBus().connect(
                LOCK_SERVICE, LOCK_PATH, "org.freedesktop.DBus.Properties",
                "PropertiesChanged", self._on_lock_signal)
        except Exception:
            pass

    @_safe_slot
    def _on_lock_signal(self, _interface, changed, invalidated):
        """com.deepin.SessionManager Locked 属性变化：立即停/复录屏。
        invalidated（属性失效通知）时重读一次拿确定值。"""
        try:
            if changed and "Locked" in changed:
                locked = _dbus_bool(changed["Locked"])
            elif invalidated and "Locked" in invalidated:
                locked = _screen_locked()
            else:
                locked = None
            if locked is not None:
                self._apply_lock_pause(locked)
        except Exception:
            pass

    def _apply_lock_pause(self, locked):
        """锁屏暂停/解锁恢复录屏。只动 recorder 进程，用户开关意愿
        （recording_on）不变；磁盘水位已停时不会误复启。"""
        if locked:
            if self.recording_on and self.recorder.proc:
                self.recorder.stop()
                self._lock_paused = True
        else:
            if self._lock_paused and self.recording_on and not self.recorder.proc:
                self.recorder.start()
            self._lock_paused = False

    def _start_collect(self, argv, quit_on_done):
        """拉起 pkexec 采集子进程并启动轮询；已在收集中返回 False（防重复）。"""
        if self._collect_proc is not None and self._collect_proc.poll() is None:
            return False
        self._collect_quit_on_done = quit_on_done
        self._collect_proc = subprocess.Popen(
            argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self._collect_started = time.time()
        if self._collect_timer is None:
            self._collect_timer = QTimer()
            self._collect_timer.timeout.connect(self._collect_poll)
        self._collect_timer.start(500)
        self._begin_collect_ui()
        return True

    @_safe_slot
    def _collect_now(self):
        """右键菜单“收集并回传日志”：只打包、不停采集、不退出托盘。

        与“退出并收集”共用 pkexec + 轮询机制（cmd_collect → collector.py，
        服务继续跑、录屏继续录）；完成后恢复菜单并定位最新回传包
        （_reveal_latest_pkg），托盘继续常驻。认证框由 pkexec 弹出，
        状态行同步提示。"""
        self._start_collect(
            ["pkexec", "--action-id", POLKIT_ACTION,
             "collectctl", "collect", "tray-collect"], False)

    @_safe_slot
    def _exit_collect(self):
        """退出前先完成一次完整采集：停止监控、打回传包，认证+采集完成后才退出托盘。

        此前 Popen(pkexec) 后立即 quit：托盘一退，认证框未获应答，pkexec 环节
        静默断掉——collectctl stop 从未执行（audit 有 pkexec 记录但无 collectctl
        记录，服务不停、out/ 全空、零留痕）。现在托盘存活轮询，收集完成后才退出；
        取消/失败则气泡提示并保留托盘，可重试。收集期间“仅退出托盘”也一并禁用。
        """
        self.recorder.stop()
        self._start_collect(
            ["pkexec", "--action-id", POLKIT_ACTION,
             "collectctl", "stop", "tray-exit"], True)

    @_safe_slot
    def _collect_poll(self):
        """轮询 pkexec 采集进程：完成才收尾；失败提示、恢复菜单并保留托盘。"""
        proc = self._collect_proc
        if proc is None:
            self._collect_timer.stop()
            return
        rc = proc.poll()
        if rc is None:
            if time.time() - self._collect_started > 300:  # 认证/打包死等超过 5 分钟
                proc.kill()
                self._collect_timer.stop()
                self._collect_proc = None
                self._restore_collect_ui()
                self.tray.showMessage("collect-agent", "收集超时未完成，托盘保留，可重试",
                                      QSystemTrayIcon.Warning, 5000)
            return
        self._collect_timer.stop()
        self._collect_proc = None
        if rc == 0:
            self._restore_collect_ui()
            self._reveal_latest_pkg()  # 打开回传目录并定位最新回传包（两种模式都要）
            if self._collect_quit_on_done:
                self.qapp.quit()  # “退出并收集”：采集完成后托盘按原设计退出
        else:
            self._restore_collect_ui()
            self.tray.showMessage("collect-agent",
                                  "收集未完成（认证取消或失败，代码 %d），托盘保留，可重试" % rc,
                                  QSystemTrayIcon.Warning, 5000)

    def _latest_pkg(self):
        """回传目录下最新的回传包路径（collect-*.tar.gz），无则 None。

        只认 .tar.gz：同名的 collect-<ts>/ 工作目录留在 OUT 下，不能选中。
        """
        out = common.out_dir()
        try:
            pkgs = [os.path.join(out, n)
                    for n in os.listdir(out)
                    if n.startswith("collect-") and n.endswith(".tar.gz")]
        except OSError:
            return None
        return max(pkgs, key=os.path.getmtime) if pkgs else None

    def _reveal_latest_pkg(self):
        """收集成功后、托盘退出前：文件管理器打开回传目录并选中最新回传包。

        首选 dde-file-manager --show-item（DDE/UOS 原生“定位并选中”）;
        命令缺失（非 DDE 桌面）或无包则退回 xdg-open 打开目录。
        纯体验增强：任何失败只留痕，绝不能拖住退出流程。
        """
        pkg = self._latest_pkg()
        try:
            if pkg:
                try:
                    subprocess.Popen(["dde-file-manager", "--show-item", pkg],
                                     stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
                    return
                except OSError:
                    pass  # 非 DDE 桌面/命令缺失 → 回退打开目录
            subprocess.Popen(["xdg-open", common.out_dir()],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            _log_crash("reveal", "打开回传目录失败（不影响退出）：%s\n" % e)

    @_safe_slot
    def _open_out_dir(self):
        """用系统文件管理器打开回传包目录（用户配置优先）。"""
        out = common.out_dir()
        os.makedirs(out, exist_ok=True)
        subprocess.Popen(["xdg-open", out])

    @_safe_slot
    def _set_out_dir(self):
        """用户自选回传包输出目录：子进程隔离弹框，持久写入配置。

        弹框放短命子进程（--dir-dialog 模式）：DDE 进程外文件对话框与宿主
        的 DBus 竞态偶发进程级 abort，_safe_slot 拦不住——子进程崩只损失
        一次选择，托盘无恙可重试。成功即写配置并建目录（立即生效：收集
        进程每次启动都重新读取 out_dir()，下一次收集直接使用新目录）。
        """
        if self._dir_proc is not None and self._dir_proc.state() != QProcess.NotRunning:
            return  # 已有对话框在跑，避免重复弹
        proc = QProcess(self.menu)
        proc.setProgram(sys.executable)
        proc.setArguments([os.path.abspath(__file__), "--dir-dialog", common.out_dir()])
        env = QProcessEnvironment.systemEnvironment()
        env.insert("QT_QPA_PLATFORMTHEME", "generic")  # 实测绕过 DDE 进程外对话框
        proc.setProcessEnvironment(env)
        proc.finished.connect(self._dir_dialog_done)
        proc.start()
        self._dir_proc = proc

    @_safe_slot
    def _dir_dialog_done(self):
        """目录对话框子进程收尾：读路径、写配置、建目录、气泡确认。"""
        proc = self._dir_proc
        self._dir_proc = None
        if proc is None:
            return
        rc = proc.exitCode()
        path = bytes(proc.readAllStandardOutput()).decode("utf-8", "replace").strip()
        proc.deleteLater()
        if rc != 0:
            self.tray.showMessage("collect-agent",
                                  "目录选择框启动失败，可重试（详见 %s）" % CRASH_LOG,
                                  QSystemTrayIcon.Warning, 5000)
            _log_crash("set-out-dir", "目录对话框子进程异常退出，代码 %d\n" % rc)
            return
        if not path or not os.path.isdir(path):
            return  # 用户取消
        try:
            common.set_out_dir(path)
            os.makedirs(path, exist_ok=True)  # 立即可见（失败不影响已写入的配置）
        except (OSError, ValueError) as e:
            self.tray.showMessage("collect-agent",
                                  "回传目录设置失败：%s（详见 %s）" % (e, CRASH_LOG),
                                  QSystemTrayIcon.Warning, 5000)
            _log_crash("set-out-dir", "%s\n" % e)
            return
        self.tray.showMessage("collect-agent",
                              "回传目录已设置：%s（已生效，收集包将输出至此）" % path,
                              QSystemTrayIcon.Information, 5000)

    @_safe_slot
    def _toggle_record(self):
        # 状态一致性：先落盘标志位，成功才改内存状态与菜单文本；
        # 失败早退（状态回滚），菜单显示与实际保持一致。
        target = not self.recording_on
        if not common.set_recording(target):
            self.tray.showMessage("collect-agent",
                                  "录屏开关设置失败（详见 %s）" % CRASH_LOG,
                                  QSystemTrayIcon.Warning, 5000)
            _log_crash("toggle-record", "录屏标志写入失败：%s" % common.RECORD_ON_FLAG)
            return
        self.recording_on = target
        if target:
            self.recorder.start()
        else:
            self.recorder.stop()
        # 不重建菜单：只更新文本并通知宿主刷新（dde-dock 对 clear+重建兼容差）
        if self.rec_action:
            self.rec_action.setText("录屏：开" if self.recording_on else "录屏：关")
            self.menu.update()

    @_safe_slot
    def _tick(self):
        # ffmpeg 自愈：意外退出（如 X 重启）时清掉死进程句柄，
        # 由下方重启逻辑拉起；正常运行 poll() 为 None 不受影响
        if self.recorder.proc and self.recorder.proc.poll() is not None:
            self.recorder.proc = None
        # 锁屏状态兑底轮询：信号丢失/托盘在锁屏期间重启时，
        # 30s 内补停/补启（None=会话服务不可用，不干预）
        locked = _screen_locked()
        if locked is not None:
            self._apply_lock_pause(locked)
        # 磁盘水位：低于 FREE_MIN_MB 自动停录屏（硬保护，持久化：重启不再自动开）
        if common.free_mb() < common.FREE_MIN_MB and self.recording_on:
            self.recording_on = False
            if not common.set_recording(False):
                _log_crash("tick", "record-on 标志清除失败（不影响停录屏）")
            self.recorder.stop()
        if self.recording_on and not self.recorder.proc:
            self.recorder.start()
        if not self.recording_on and self.recorder.proc:
            self.recorder.stop()
        self.recorder.trim()
        if self.head_action is not None:
            self.head_action.setText(self._head_text())
        if self.rec_action is not None:
            self.rec_action.setText("录屏：开" if self.recording_on else "录屏：关")

    def run(self):
        # 主动退出留痕（机制承载）：任何正常退出路径（仅退出托盘/收集完成）
        # 都经 aboutToQuit 写 suppress；意外死亡（abort/kill -9）不会触发
        # → 保活守护据此区分“用户主动退”与“意外死亡”，后者自动复活
        self.qapp.aboutToQuit.connect(_write_tray_suppress)
        sys.exit(self.qapp.exec_())


if __name__ == "__main__":
    # 子模式：目录对话框短命进程（由托盘 QProcess 拉起，见 _set_out_dir）
    if len(sys.argv) > 1 and sys.argv[1] == "--dir-dialog":
        _run_dir_dialog()
        sys.exit(0)
    # 单实例自愈：杀掉残留旧实例（旧实例若带病运行会抢占任务栏图标）。
    # 排除 --dir-dialog 子进程：托盘重启不能误杀用户正开着的目录对话框
    me = os.getpid()
    for pid in os.listdir("/proc"):
        if pid.isdigit() and int(pid) != me:
            try:
                with open("/proc/%s/cmdline" % pid, "rb") as f:
                    cmd = f.read()
                if b"rectray.py" in cmd and b"--dir-dialog" not in cmd:
                    os.kill(int(pid), 15)
            except (OSError, IOError):
                pass
    _kill_orphan_recorders()
    time.sleep(0.5)  # 等旧实例释放 D-Bus 名字
    Tray().run()
