# -*- coding: utf-8 -*-
"""collect-agent 停止采集：证据倾倒 + manifest 生成 + 自动打包。

触发：collectctl stop（托盘右键 → pkexec collectctl stop）。
输出：/var/lib/collect-agent/out/collect-<时间>.tar.gz（一次回传，同名包）。
manifest 自动生成：版本/架构/时间窗（FAULT_SINCE=会话开始）全自动，人工只需补现象描述。
"""
import json
import os
import shutil
import time

import common
from common import run

OUT = common.out_dir()  # 每进程启动时读取：用户配置的回传目录优先，未配置用默认


def _copy_capped(src, dst, cap_mb=200):
    """拷贝目录/文件，总量封顶 cap_mb，防止 /var/log 里的巨型文件把包撑爆。"""
    budget = cap_mb * 1024 * 1024
    for root, _dirs, files in os.walk(src):
        for f in files:
            fp = os.path.join(root, f)
            rel = os.path.relpath(fp, src)
            try:
                size = os.path.getsize(fp)
            except OSError:
                continue
            if size > budget:
                continue
            dst_f = os.path.join(dst, rel)
            os.makedirs(os.path.dirname(dst_f), exist_ok=True)
            try:
                shutil.copy2(fp, dst_f)
                budget -= size
            except (IOError, OSError):
                pass
            if budget <= 0:
                return


def _coredumps(dst):
    """coredumpctl list + dump 所有 core 到 coredump/ 目录。"""
    listing = run(["coredumpctl", "list", "--no-pager"])
    with open(os.path.join(dst, "coredumpctl-list.txt"), "w") as f:
        f.write(listing)
    if "No coredumps found" in listing or "cannot" in listing.lower():
        return
    for ln in listing.splitlines():
        parts = ln.split()
        if not parts or not parts[0].isdigit():
            continue
        res = run(["coredumpctl", "dump", parts[0], os.path.join(dst, "coredump-%s" % parts[0])],
                  timeout=120)
        if not os.path.exists(os.path.join(dst, "coredump-%s" % parts[0])):
            continue


def _copytree(src, dst):
    """copytree 的 Python 3.7 兼容版（dirs_exist_ok 是 3.8+）。"""
    for root, _dirs, files in os.walk(src):
        rel = os.path.relpath(root, src)
        os.makedirs(os.path.join(dst, rel), exist_ok=True)
        for f in files:
            try:
                shutil.copy2(os.path.join(root, f), os.path.join(dst, rel, f))
            except (IOError, OSError):
                pass


def _notify(title, body):
    common.notify(title, body)


def collect(stop_reason="manual"):
    ts = time.strftime("%Y%m%d-%H%M%S")
    since = common.session_started() or "unknown"
    until = time.strftime("%Y-%m-%d %H:%M:%S")
    work = os.path.join(OUT, "collect-" + ts)
    try:
        tar = _collect_impl(work, since, until, stop_reason)
    except Exception:
        # 失败必须留痕：pkexec 环境下 stderr 无人可见
        import traceback
        err = traceback.format_exc()
        try:
            with open(os.path.join(OUT, "collect-error.log"), "a") as f:
                f.write("%s %s\n%s\n" % (time.strftime("%F %T"), stop_reason, err))
            _notify("collect-agent 采集失败", "详见 /var/lib/collect-agent/out/collect-error.log")
        except Exception:  # noqa: BLE001
            pass
        raise
    _notify("collect-agent 采集完成", os.path.basename(tar) + "（%d MB）"
            % (os.path.getsize(tar) // (1024 * 1024)))
    return tar


def _collect_impl(work, since, until, stop_reason):
    """采集主体（返回 tar 路径）。任何异常由上层落盘留痕。"""
    os.makedirs(work)

    # 1. 环形缓冲（原始证据流）
    ring_dst = os.path.join(work, "ring")
    os.makedirs(ring_dst)
    if os.path.isdir(common.RING_DIR):
        _copytree(common.RING_DIR, ring_dst)

    # 2. 录屏片段（托盘写的 /var/tmp/collect-agent/record）
    if os.path.isdir(common.REC_TMP_DIR) and os.listdir(common.REC_TMP_DIR):
        _copytree(common.REC_TMP_DIR, os.path.join(work, "record"))

    # 3. journal 全量导出（含上一次启动——很多问题重启后现场就没了；
    #    内核日志单独导出，oops/驱动报错检索不再沉浸在海量用户态日志里）
    os.makedirs(os.path.join(work, "journal"))
    run("journalctl --no-pager -o short-precise > %s" %
        os.path.join(work, "journal", "boot-current.log"), timeout=300)
    run("journalctl --no-pager -o short-precise -b -1 > %s" %
        os.path.join(work, "journal", "boot-prev.log"), timeout=300)
    run("journalctl --no-pager -k -b 0 > %s" %
        os.path.join(work, "journal", "boot-current-kernel.log"), timeout=120)
    run("journalctl --no-pager -k -b -1 > %s" %
        os.path.join(work, "journal", "boot-prev-kernel.log"), timeout=120)

    # 4. audit（auditd 若在跑）
    ausearch = run("ausearch -i -ts today 2>/dev/null | tail -c 20000000", timeout=120)
    if ausearch and not ausearch.startswith("ERR"):
        with open(os.path.join(work, "audit-today.log"), "w") as f:
            f.write(ausearch)

    # 5. coredump
    os.makedirs(os.path.join(work, "coredump"), exist_ok=True)
    _coredumps(os.path.join(work, "coredump"))

    # 6. /var/log（全量，方案 A：用户拍板不再封顶；日志以文本为主 tar 压缩率高。
    #    _copytree 逐文件 try/except：个别文件权限/删除竞态只跳过该文件，不挡整体）
    _copytree("/var/log", os.path.join(work, "var-log"))

    # 6b. 当前用户 ~/.cache/deepin（dde 应用缓存/痕迹，封顶 200MB）。
    # "当前用户"来源：pkexec 会把发起者 uid 写入 PKEXEC_UID 环境变量；
    # 非 pkexec 路径（如 sudo collectctl collect）兑底收 /home 下全部普通用户。
    import pwd
    uids = []
    peuid = os.environ.get("PKEXEC_UID", "")
    if peuid.isdigit():
        uids.append(int(peuid))
    else:
        try:
            for d in os.listdir("/home"):
                try:
                    st = os.stat(os.path.join("/home", d))
                    if st.st_uid >= 1000:
                        uids.append(st.st_uid)
                except OSError:
                    pass
        except OSError:
            pass
    seen = set()
    for uid in uids:
        if uid in seen:
            continue
        seen.add(uid)
        try:
            cache = os.path.join(pwd.getpwuid(uid).pw_dir, ".cache", "deepin")
        except KeyError:
            continue
        if os.path.isdir(cache):
            _copy_capped(cache, os.path.join(work, "cache-deepin-%d" % uid), cap_mb=200)

    # 7. 网络状态全量快照
    net = {
        "nmcli-general": run("nmcli general status"),
        "nmcli-devices": run("nmcli -f all device status"),
        "connections": run("nmcli -f all connection show"),
        "ip-addr": run("ip addr"),
        "ip-route": run(["ip", "route"]),
        "resolv.conf": run("cat /etc/resolv.conf"),
        "arp": run(["ip", "neigh"]),
    }
    with open(os.path.join(work, "network-snapshot.txt"), "w") as f:
        for k, v in net.items():
            f.write("=== %s ===\n%s\n\n" % (k, v))

    # 8. 基线与当前文件清单（含差异日志已在 ring）
    for f_ in ("reference.json", "current.json"):
        p = os.path.join(common.BASELINE_DIR, f_)
        if os.path.exists(p):
            shutil.copy2(p, work)

    # 9. 系统信息 + manifest
    #    （dpkg -l / arch / os-release / uname 上轮已确认够用，本轮补：
    #    CPU 明细、内存、磁盘布局、机型/BIOS —— 客户环境画像与批量比对用）
    sysinfo = {
        "arch": run(["dpkg", "--print-architecture"]),
        "uname": run(["uname", "-a"]),
        "os": run("grep PRETTY_NAME /etc/os-release"),
        "dpkg_list": run("dpkg -l"),
        "timedatectl": run(["timedatectl"]),
        "failed_units": run("systemctl --failed --no-pager"),
        "free_mb_at_collect": common.free_mb(),
        "lscpu": run("lscpu"),
        "meminfo_head": run("head -5 /proc/meminfo"),
        "lsblk": run("lsblk -o NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT"),
        "machine": run("for f in sys_vendor product_name product_version board_name "
                        "bios_vendor bios_version bios_date; do echo \"$f=$(cat "
                        "/sys/class/dmi/id/$f 2>/dev/null)\"; done; dmidecode -t system "
                        "-t bios 2>/dev/null | grep -v '^#\|^\s*$'"),
    }
    with open(os.path.join(work, "dpkg-l.txt"), "w") as f:
        f.write(sysinfo.pop("dpkg_list"))
    with open(os.path.join(work, "sysinfo.txt"), "w") as f:
        for k in ("arch", "uname", "os", "lscpu", "meminfo_head", "lsblk", "machine",
                  "timedatectl", "failed_units"):
            f.write("=== %s ===\n%s\n\n" % (k, sysinfo.get(k, "")))
    manifest = {
        "collect_time": until,
        "fault_since": since,      # 会话开始即采集窗口起点
        "fault_until": until,
        "stop_reason": stop_reason,
        "sysinfo": sysinfo,
        "contents": sorted(os.listdir(work)),
    }
    with open(os.path.join(work, "00-manifest.json"), "w") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    with open(os.path.join(work, "00-manifest.md"), "w") as f:
        f.write("# 采集包 manifest\n\n- 架构: %s\n- 系统: %s\n- 内核: %s\n"
                % (sysinfo["arch"], sysinfo["os"], sysinfo["uname"]))
        f.write("- 时间窗 FAULT_SINCE=%s / FAULT_UNTIL=%s\n" % (since, until))
        f.write("- 停止原因: %s\n\n## 待人工补充（三问画像）\n\n" % stop_reason)
        f.write("- 现象描述：\n- 必现吗？概率：\n- 单机还是批量：\n- 何时开始（升级/变更前后）：\n")

    # 10. 插件 dump 通道
    if os.path.isdir(common.PLUG_DIR):
        for f_ in sorted(os.listdir(common.PLUG_DIR)):
            if f_.endswith((".sh", ".py")) and not f_.startswith("."):
                run(["/bin/sh", os.path.join(common.PLUG_DIR, f_), "dump",
                     os.path.join(work, "plugin-" + f_ + ".out")], timeout=60)

    # 11. 打包回传
    tar = work + ".tar.gz"
    run("tar czf %s -C %s %s" % (tar, OUT, os.path.basename(work)), timeout=600)
    size_mb = os.path.getsize(tar) // (1024 * 1024)
    print("采集完成：%s (%d MB)" % (tar, size_mb))
    print("目录：%s" % work)
    return tar


if __name__ == "__main__":
    import sys
    common.ensure_user_conf()  # root 侧保底建用户配置目录（postinst 已建，幂等）
    collect(sys.argv[1] if len(sys.argv) > 1 else "manual")
