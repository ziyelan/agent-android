#!/system/bin/sh
MODDIR="/data/adb/phone-bridge"
BIN="$MODDIR/phone-remote"
PIDFILE="$MODDIR/daemon.pid"

# 等待系统启动完成
while [ "$(getprop sys.boot_completed)" != "1" ]; do
    sleep 2
done

mkdir -p "$MODDIR/state"
chmod 700 "$MODDIR" "$MODDIR/state"

# 仅允许来自 tailscale0 接口的 TCP 8022 连接（幂等写入）
iptables -C INPUT -p tcp --dport 8022 ! -i tailscale0 -j DROP 2>/dev/null || \
    iptables -I INPUT -p tcp --dport 8022 ! -i tailscale0 -j DROP
ip6tables -C INPUT -p tcp --dport 8022 -j DROP 2>/dev/null || \
    ip6tables -I INPUT -p tcp --dport 8022 -j DROP

# 确保运行时 /data/local/tmp/u2.jar 存在
if [ -f "$MODDIR/u2.jar" ] && [ ! -f "/data/local/tmp/u2.jar" ]; then
    cp "$MODDIR/u2.jar" /data/local/tmp/u2.jar
    chown 2000:2000 /data/local/tmp/u2.jar
    chmod 644 /data/local/tmp/u2.jar
fi

# 防止重复启动
if [ -f "$PIDFILE" ]; then
    OLD_PID="$(cat "$PIDFILE" 2>/dev/null)"
    if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null; then
        exit 0
    fi
fi

nohup "$BIN" serve :8022 >>"$MODDIR/daemon.err" 2>&1 &
echo $! > "$PIDFILE"
