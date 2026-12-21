#!/bin/sh
# 探针 30-env-anomalies：陌生文件/环境状态清单（dump 协议）
# 适用问题类型：环境被第三方改动 / 更新后出问题 / 日志质量问题
# 手段来源："不属于系统的东西"识别模式——dpkg -S 查不到的 NM dispatcher
#           脚本、systemd 单元、定时任务、非标准路径常驻进程；以及三处
#           调试层开关状态（回答"哪些调试日志开着、是谁开的"）。
# 协议：start=no-op；dump <输出文件>（root 下被 collector 调用）
case "$1" in
  start) exit 0 ;;
esac
[ "$1" = "dump" ] || exit 0
OUT="$2"
[ -n "$OUT" ] || exit 0

ownership() {  # $1=文件路径：有包归属输出包名，无归属标 [无包归属-陌生]
    pkg=$(dpkg -S -- "$1" 2>/dev/null | cut -d: -f1 | head -1)
    [ -n "$pkg" ] && echo "$1  (包: $pkg)" || echo "$1  [无包归属-陌生]"
}

{
echo "=== NM dispatcher.d / conf.d 文件与归属 ==="
for f in $(find /etc/NetworkManager/dispatcher.d /etc/NetworkManager/conf.d \
             -maxdepth 2 -type f 2>/dev/null | sort); do
    ownership "$f"
done
echo
echo "=== /etc/systemd/system 下普通文件与归属（含自装单元）==="
find /etc/systemd/system -type f 2>/dev/null | grep -v "wants/\|\.wants/" | sort | while read -r f; do
    ownership "$f"
done
echo
echo "=== 定时任务 ==="
echo "--- root crontab ---"
crontab -l 2>/dev/null || echo "(空或不可用)"
echo "--- /var/spool/cron/crontabs ---"
ls -la /var/spool/cron/crontabs 2>/dev/null || echo "(无)"
for f in /var/spool/cron/crontabs/*; do
    [ -f "$f" ] && { echo "-- $(basename "$f") --"; cat "$f"; }
done 2>/dev/null
echo "--- /etc/cron.d ---"
ls -la /etc/cron.d 2>/dev/null || echo "(无)"
for f in /etc/cron.d/*; do
    [ -f "$f" ] && { echo "-- $f --"; head -20 "$f"; }
done 2>/dev/null
echo "--- at 队列 ---"
atq 2>/dev/null || echo "(无)"
echo
echo "=== 常驻进程 exe 非标准路径（第三方安装痕迹）==="
for pid in $(ls /proc 2>/dev/null | grep -E '^[0-9]+$'); do
    exe=$(readlink "/proc/$pid/exe" 2>/dev/null) || continue
    case "$exe" in
        /usr/bin/*|/usr/sbin/*|/bin/*|/sbin/*|/usr/lib/*|/lib/*|/opt/ukui/*) ;;
        *) [ -n "$exe" ] && echo "pid=$pid exe=$exe  cmd: $(tr '\0' ' ' < /proc/$pid/cmdline 2>/dev/null | cut -c1-120)" ;;
    esac
done | sort -u | head -60
echo
echo "=== 调试层开关状态（哪些日志开着）==="
echo "--- systemd LogLevel/LogTarget ---"
grep -E "^\s*(LogLevel|LogTarget|DumpCore)" /etc/systemd/system.conf 2>/dev/null || echo "(默认)"
echo "--- journald.conf.d 落地文件 ---"
ls -la /etc/systemd/journald.conf.d/ 2>/dev/null || echo "(无)"
grep -h "^\s*\(Storage\|MaxLevel\|RateLimit\)" /etc/systemd/journald.conf.d/*.conf 2>/dev/null
echo "--- NM conf.d 日志级别 ---"
grep -h "^\s*level\s*=\|^\s*domains\s*=" /etc/NetworkManager/conf.d/*.conf 2>/dev/null || echo "(默认)"
echo "--- deepin 调试配置工具 ---"
command -v deepin-debug-config >/dev/null 2>&1 \
    && echo "deepin-debug-config: 已安装（安装时由 postinst 全模块开 debug，卸载时关闭）" \
    || echo "deepin-debug-config: 未安装"
} > "$OUT" 2>/dev/null
exit 0
