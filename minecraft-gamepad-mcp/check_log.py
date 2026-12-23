"""检查 ContentLog：在哪里、多久写一次、延迟多少、行为包是不是新版。
用法：python check_log.py  然后 5 秒内切回游戏，在世界里走动，约 35 秒。"""
import time

from telemetry import find_content_logs, read_telemetry

logs = find_content_logs()
if not logs:
    raise SystemExit("找不到 ContentLog 文件")
path = logs[0]
print("日志文件:", path)
print("请在 5 秒内切回游戏并走动…")
time.sleep(5)

size, last, flushes = path.stat().st_size, time.time(), 0
end = last + 30
while time.time() < end:
    time.sleep(0.1)
    new = path.stat().st_size
    if new == size:
        continue
    now = time.time()
    s = read_telemetry(max_age_s=1e12)
    if s is None:
        info = "没有 MC_TEL 记录"
    elif s.t_ms == 0:
        info = "没有时间戳(旧行为包)"
    else:
        info = f"延迟 {now - s.t_ms / 1000:.1f}s"
    print(f"写入 +{new - size} 字节，距上次 {now - last:.1f}s，{info}")
    size, last, flushes = new, now, flushes + 1
print(f"30 秒内共写入 {flushes} 次")
