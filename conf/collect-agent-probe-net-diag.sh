#!/bin/sh
# 探针 10-net-diag：网络现象拆层判定矩阵 + 驱动计数器快照（dump 协议）
# 适用问题类型：断网 / 网卡被开关 / DHCP / DNS / 认证准入类
# 手段来源：网络诊断矩阵（现象拆层：链路->网关->外网->DNS->HTTP 逐层定性，
#           网关通而 DNS/HTTP 不通即"疑似准入"）+ 驱动层计数器对比
#           （iw station dump / ethtool -S / ip -s link / NM 租约）
# 协议：start=no-op；dump <输出文件> 写入专项数据（root 下被 collector 调用）
case "$1" in
  start) exit 0 ;;
esac
[ "$1" = "dump" ] || exit 0
OUT="$2"
{
echo "=== rfkill 开关状态 ==="
rfkill list 2>/dev/null || echo "(无 rfkill)"
echo
echo "=== nmcli radio ==="
nmcli radio all 2>/dev/null
echo
echo "=== 网卡错误/丢弃计数 (ip -s link) ==="
ip -s link 2>/dev/null
echo
echo "=== 每网卡链路/驱动 (ethtool) ==="
for d in $(ls /sys/class/net 2>/dev/null); do
    [ "$d" = "lo" ] && continue
    echo "--- $d ---"
    ethtool "$d" 2>/dev/null | grep -E "Speed|Duplex|Link detected|Port" || echo "(ethtool 不可用)"
    ethtool -i "$d" 2>/dev/null | head -6
    ethtool -S "$d" 2>/dev/null | grep -iE "error|drop|fail|reset|timeout" | head -20
done
echo
echo "=== 无线站点明细 (iw station dump，有无线网卡时) ==="
for phy in $(ls /sys/class/ieee80211 2>/dev/null); do
    dev=$(ls "/sys/class/ieee80211/$phy/device/net" 2>/dev/null | head -1)
    [ -n "$dev" ] || continue
    echo "--- $phy / $dev ---"
    iw dev "$dev" station dump 2>/dev/null | grep -E "signal|tx bitrate|rx bitrate|failed|retries" || echo "(未连接或 iw 不可用)"
done
echo
echo "=== NM 租约四件套 (nmcli -f DHCP4) ==="
for d in $(nmcli -t -f DEVICE,TYPE device status 2>/dev/null | grep -E "ethernet|wifi" | cut -d: -f1); do
    echo "--- $d ---"
    nmcli -f DHCP4 device show "$d" 2>/dev/null | head -25
done
} > "$OUT" 2>/dev/null

# ---- 现象拆层判定矩阵（追加在文件尾部，结论行供非专家直接读）----
GATEWAY=$(ip route 2>/dev/null | awk '/^default/{print $3; exit}')
IFACE=$(ip route 2>/dev/null | awk '/^default/{print $5; exit}')
CARRIER=$(cat "/sys/class/net/$IFACE/carrier" 2>/dev/null)
{
echo
echo "=== 拆层判定矩阵 (iface=$IFACE gateway=${GATEWAY:-无}) ==="
[ "$CARRIER" = "1" ] && echo "L2 链路:        通 (carrier=1)" || echo "L2 链路:        断 (carrier=$CARRIER) —— 网线/驱动/硬开关层"
if [ -n "$GATEWAY" ]; then
    if ping -c 2 -W 2 "$GATEWAY" >/dev/null 2>&1; then
        echo "L3 网关:        通 (ping $GATEWAY)"
        ping -c 2 -W 2 223.5.5.5 >/dev/null 2>&1 \
            && echo "L3 外网:        通 (ping 223.5.5.5)" \
            || echo "L3 外网:        不通 —— 可能内网隔离，也可能是出口故障"
        GWPORT=$(timeout 3 python3 -c "import socket;socket.create_connection(('$GATEWAY',53),2);print('open')" 2>/dev/null || echo closed)
        echo "网关 TCP 53:    $GWPORT"
        if getent hosts www.baidu.com >/dev/null 2>&1; then
            echo "DNS 解析:       通"
            CODE=$(curl -m 5 -so /dev/null -w '%{http_code}' http://www.baidu.com 2>/dev/null)
            [ "$CODE" = "200" ] || [ "$CODE" = "302" ] \
                && echo "HTTP:           通 ($CODE)" \
                || echo "HTTP:           异常 ($CODE) —— 网关/DNS 都通而 HTTP 不通，疑似准入认证/代理"
        else
            echo "DNS 解析:       断 —— 网关通而 DNS 不通，疑似准入认证或 DNS 劫持"
        fi
    else
        echo "L3 网关:        断 (ping $GATEWAY) —— 链路层之上即断，查 DHCP/交换机/认证"
    fi
else
    echo "默认网关:       无 —— 未拿到 IP，查 DHCP/认证"
fi
} >> "$OUT" 2>/dev/null
exit 0
