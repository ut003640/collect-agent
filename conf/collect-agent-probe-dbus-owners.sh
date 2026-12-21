#!/bin/sh
# 探针 20-dbus-owners：D-Bus "谁干的"静态快照（dump 协议）
# 适用问题类型：配置被改/网卡被开关/输入注入 等"谁干的"类问题
# 手段来源：D-Bus 观测进化链——monitor.py 常驻 dbus-monitor 抓动态调用流，
#           本探针在停止采集时补静态快照：当前总线上有哪些名字、各属于哪个
#           pid/exe/父进程/关键环境变量（QT_ACCESSIBILITY 等无障碍注入痕迹）。
#           动态流 + 静态快照互相印证，事后反查"总线名->pid->启动环境"。
# 协议：start=no-op；dump <输出文件>（root 下被 collector 调用）
case "$1" in
  start) exit 0 ;;
esac
[ "$1" = "dump" ] || exit 0
OUT="$2"
[ -n "$OUT" ] || exit 0

dump_bus() {  # $1=标签 $2...=busctl 参数
    label=$1; shift
    echo "=== $label 总线名快照 ==="
    busctl list "$@" 2>/dev/null | head -200 || echo "(busctl 不可用)"
    echo
}

scan_pids() {  # 从 stdin 提取 PID 列，输出 exe/cmdline/ppid/关键环境变量
    for pid in $(awk '{for(i=1;i<=NF;i++) if($i ~ /^[0-9]+$/ && $i>0){print $i; break}}' | sort -un | head -120); do
        [ -d "/proc/$pid" ] || continue
        exe=$(readlink "/proc/$pid/exe" 2>/dev/null)
        ppid=$(awk '/^PPid:/{print $2}' "/proc/$pid/status" 2>/dev/null)
        cmd=$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | cut -c1-160)
        echo "--- pid=$pid ppid=$ppid exe=${exe:-?}"
        echo "    cmd: ${cmd:-（无，可能是内核线程/已退出）}"
        env_hits=$(tr '\0' '\n' < "/proc/$pid/environ" 2>/dev/null \
            | grep -E "^(QT_ACCESSIBILITY|QT_LINUX_ACCESSIBILITY_ALWAYS_ON|GTK_MODULES|NO_AT_BRIDGE|QT_IM_MODULE)=" )
        [ -n "$env_hits" ] && echo "$env_hits" | sed 's/^/    env: /'
    done
}

{
echo "# 说明：monitor.py 的 dbus-monitor 常驻流(ring/dbus*.log)记录了调用动态；"
echo "# 本文件是停止采集时刻的总线静态快照，用于把动态流里的 :1.x/总线名落到具体进程。"
echo
dump_bus "system"
busctl list --system 2>/dev/null | scan_pids
echo
echo "=== 关键环境变量扫描说明 ==="
echo "# QT_ACCESSIBILITY=1 / QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1 出现即无障碍输入"
echo "# 注入通道被打开（第三方 GUI 常借此模拟点击），GTK_MODULES 含 gail/atk 同理。"
echo
# 会话总线：优先 PKEXEC_UID（pkexec 发起者），否则收 /home 下普通用户
UIDS=""
if [ -n "$PKEXEC_UID" ]; then UIDS="$PKEXEC_UID"
else
    for d in /home/*; do
        u=$(stat -c %u "$d" 2>/dev/null) || continue
        [ "$u" -ge 1000 ] && UIDS="$UIDS $u"
    done
fi
for u in $UIDS; do
    echo "=== session bus (uid=$u) ==="
    DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$u/bus" \
        timeout 10 busctl --user list 2>/dev/null | head -120 || echo "(会话总线不可达)"
    echo
    DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$u/bus" \
        timeout 10 busctl --user list 2>/dev/null | scan_pids
done
} > "$OUT" 2>/dev/null
exit 0
