#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""collect-agent 托盘（用户会话，PyQt5）。

- 托盘图标常驻；右键菜单：状态 / 停止采集并收集 / 录屏开关 / 退出托盘
- 录屏环形缓冲：ffmpeg x11grab 分段落盘，只保留最近 N 段；停止采集时全部保留
- 停止动作走 pkexec collectctl stop（root），托盘自身不持 root
- 兜底：托盘死了不影响采集（守护进程独立），CLI `collectctl stop` 永远可用
"""
import functools
import os
import subprocess
import sys
import time
import traceback

sys.path.insert(0, "/usr/lib/collect-agent")
import common  # noqa: E402

from PyQt5.QtCore import QTimer  # noqa: E402
from PyQt5.QtGui import QColor, QIcon, QPainter  # noqa: E402
from PyQt5.QtWidgets import QAction, QFileDialog, QMenu, QSystemTrayIcon  # noqa: E402

SEG_SECONDS = 60
KEEP_SEGMENTS = 30  # 环形保留 30 分钟；停止采集后片段全部保留进回传包
CRASH_LOG = "/var/tmp/collect-agent/tray-crash.log"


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
        try:
            self.proc = subprocess.Popen(
                ["ffmpeg", "-y", "-f", "x11grab", "-framerate", "10",
                 "-video_size", "1280x720", "-i", self.display,
                 "-force_key_frames", "expr:gte(t,n_forced*%d)" % SEG_SECONDS,
                 "-f", "segment", "-segment_time", str(SEG_SECONDS),
                 "-segment_format", "matroska", "-strftime", "1", seg],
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
        self.recorder = Recorder()
        self.recording_on = not os.path.exists(os.path.join(common.RUN_DIR, "record-off"))
        self._build_menu()              # 菜单一次性构建；运行期只改 QAction 文本
        self.tray.setContextMenu(self.menu)
        self.tray.setToolTip("collect-agent：问题复现后右键 → 退出并收集回传包")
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
        exit_collect = QAction("退出并收集回传包…", self.menu)
        exit_collect.triggered.connect(self._exit_collect)
        self.menu.addAction(exit_collect)
        open_out = QAction("打开回传目录", self.menu)
        open_out.triggered.connect(self._open_out_dir)
        self.menu.addAction(open_out)
        set_out = QAction("设置回传目录…", self.menu)
        set_out.triggered.connect(self._set_out_dir)
        self.menu.addAction(set_out)
        quit_ = QAction("仅退出托盘（不采集）", self.menu)
        quit_.triggered.connect(self.qapp.quit)
        self.menu.addAction(quit_)

    @_safe_slot
    def _exit_collect(self):
        """退出前先完成一次完整采集：停止监控、打回传包，认证+采集完成后才退出托盘。

        此前 Popen(pkexec) 后立即 quit：托盘一退，认证框未获应答，pkexec 环节
        静默断掉——collectctl stop 从未执行（audit 有 pkexec 记录但无 collectctl
        记录，服务不停、out/ 全空、零留痕）。现在托盘存活轮询，收集完成后才退出；
        取消/失败则气泡提示并保留托盘，可重试。
        """
        if self._collect_proc is not None and self._collect_proc.poll() is None:
            return  # 已在收集中，避免重复拉起
        self.recorder.stop()
        self._collect_proc = subprocess.Popen(
            ["pkexec", "collectctl", "stop", "tray-exit"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self._collect_started = time.time()
        self._collect_timer = QTimer()
        self._collect_timer.timeout.connect(self._collect_poll)
        self._collect_timer.start(500)

    @_safe_slot
    def _collect_poll(self):
        """轮询 pkexec 采集进程：完成才退出托盘；失败提示并保留托盘。"""
        proc = self._collect_proc
        if proc is None:
            self._collect_timer.stop()
            return
        rc = proc.poll()
        if rc is None:
            if time.time() - self._collect_started > 300:  # 认证/打包死等超过 5 分钟
                proc.kill()
                self._collect_timer.stop()
                self.tray.showMessage("collect-agent", "收集超时未完成，托盘保留，可重试",
                                      QSystemTrayIcon.Warning, 5000)
            return
        self._collect_timer.stop()
        self._collect_proc = None
        if rc == 0:
            self._reveal_latest_pkg()  # 退出前自动定位选中回传包（尽力而为）
            self.qapp.quit()  # 采集与停守护进程均完成，托盘按原设计退出
        else:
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
        """用户自选回传包输出目录：持久写入配置，root 侧收集时读取。

        取消/失败均不改动现有配置；成功后气泡提示"下次收集生效"。
        """
        # DontUseNativeDialog：PyQt 原生对话框在 DDE 会话下集成崩溃高发点
        # （进程级 abort，_safe_slot 拦不住，表现为"选完目录托盘消失"）。
        # Qt 内置对话框功能等价，牺牲一点观感换稳定。
        d = QFileDialog.getExistingDirectory(
            self.menu, "选择回传包输出目录", common.out_dir(),
            options=QFileDialog.ShowDirsOnly | QFileDialog.DontUseNativeDialog)
        if not d:
            return  # 用户取消
        try:
            common.set_out_dir(d)
        except (OSError, ValueError) as e:
            self.tray.showMessage("collect-agent",
                                  "回传目录设置失败：%s（详见 %s）" % (e, CRASH_LOG),
                                  QSystemTrayIcon.Warning, 5000)
            _log_crash("set-out-dir", "%s\n" % e)
            return
        self.tray.showMessage("collect-agent",
                              "回传目录已设置为：%s（下次收集生效）" % d,
                              QSystemTrayIcon.Information, 5000)

    @_safe_slot
    def _toggle_record(self):
        # 状态一致性：先落盘标志位，成功才改内存状态与菜单文本；
        # 失败早退（状态回滚），菜单显示与实际保持一致。
        target = not self.recording_on
        flag = os.path.join(common.RUN_DIR, "record-off")
        try:
            if target:  # 开：删标志位
                if os.path.exists(flag):
                    os.remove(flag)
            else:       # 关：写标志位
                os.makedirs(common.RUN_DIR, exist_ok=True)
                open(flag, "w").close()
        except OSError as e:
            self.tray.showMessage("collect-agent",
                                  "录屏开关设置失败：%s（详见 %s）" % (e, CRASH_LOG),
                                  QSystemTrayIcon.Warning, 5000)
            _log_crash("toggle-record", "标志位写入失败：%s\n" % e)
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
        # 磁盘水位：低于 FREE_MIN_MB 自动停录屏（硬保护）
        if common.free_mb() < common.FREE_MIN_MB and self.recording_on:
            self.recording_on = False
            try:
                os.makedirs(common.RUN_DIR, exist_ok=True)
                open(os.path.join(common.RUN_DIR, "record-off"), "w").close()
            except OSError:
                _log_crash("tick", "record-off 标志写入失败（不影响停录屏）")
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
        sys.exit(self.qapp.exec_())


if __name__ == "__main__":
    # 单实例自愈：杀掉残留旧实例（旧实例若带病运行会抢占任务栏图标）
    me = os.getpid()
    for pid in os.listdir("/proc"):
        if pid.isdigit() and int(pid) != me:
            try:
                with open("/proc/%s/cmdline" % pid, "rb") as f:
                    if b"rectray.py" in f.read():
                        os.kill(int(pid), 15)
            except (OSError, IOError):
                pass
    time.sleep(0.5)  # 等旧实例释放 D-Bus 名字
    Tray().run()
