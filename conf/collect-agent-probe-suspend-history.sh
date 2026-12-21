#!/bin/sh
# 探针 40-suspend-history：挂起/唤醒历史 + 开关机时间线（dump 协议）
# 适用问题类型：挂起唤醒后异常（断网/外设丢失/卡顿）/ 偶现问题的时段画像
# 手段来源：48h 挂起唤醒历史提取（journal 的 systemd-logind/suspend 单元）
#           + last -x 开关机时间线。偶现问题先看"故障时刻是否刚唤醒"。
# 协议：start=no-op；dump <输出文件>（root 下被 collector 调用）
case "$1" in
  start) exit 0 ;;
esac
[ "$1" = "dump" ] || exit 0
OUT="$2"
{
echo "=== 挂起/唤醒历史（近 48h，logind/suspend 单元）==="
journalctl --no-pager -o short-precise \
    -u systemd-logind -u systemd-suspend -u systemd-sleep \
    --since "48 hours ago" 2>/dev/null | tail -400 \
    || echo "(journalctl 不可用)"
echo
echo "=== 内核 PM 行（近 48h，兜底 grep）==="
journalctl --no-pager -k --since "48 hours ago" 2>/dev/null \
    | grep -iE "suspend|resume|wake|hibernat" | tail -100 || echo "(无)"
echo
echo "=== 开关机时间线（last -x，最近 50 条）==="
last -x -n 50 2>/dev/null || echo "(last 不可用)"
echo
echo "=== 本次启动时刻 ==="
uptime -s 2>/dev/null || who -b 2>/dev/null || echo "(不可用)"
echo
echo "=== pm-utils 旧日志（存在时）==="
ls -la /var/log/pm-suspend.log 2>/dev/null \
    && tail -100 /var/log/pm-suspend.log \
    || echo "(无 pm-utils 日志)"
} > "$OUT" 2>/dev/null
exit 0
