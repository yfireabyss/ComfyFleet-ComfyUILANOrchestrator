"""主机状态样本的纯函数工具（不依赖 fastapi，方便单测）。"""


def _sample_util(sample):
    """一帧主机样本里本机最高 GPU 利用率。

    ⚠ 落盘日志的结构是 {at, host, gpus:[{name, util_pct, ...}]} —
    没有 gpuMax 字段（那是 tracker._host_samples 的格式）。
    旧代码读 sample.get('gpuMax')，永远是 None → util 恒 0 →
    find_recent_busy_start 永远找不到「忙」→ worker 重启后的进度恢复从没生效过。
    """
    util = sample.get("gpuMax")
    if util is not None:
        return util
    gpus = sample.get("gpus") or []
    best = 0
    for g in gpus:
        if isinstance(g, dict):
            v = g.get("util_pct")
            if v is not None and v > best:
                best = v
    return best


def find_busy_start(samples, busy_threshold=30):
    """在一段主机样本里找「当前这段 GPU 连续忙」的起点（毫秒时间戳）。

    从最新一帧往前找：只要 GPU 还忙就继续往前，直到遇到空闲帧 ——
    那个空闲帧的时刻就是任务开始前（GPU 开始忙之前）的时刻。
    当前 GPU 不忙（最新帧 util < 阈值）或没有样本时返回 None。
    """
    rows = []
    for s in samples:
        if not isinstance(s, dict):
            continue
        at = s.get("at")
        if at is None:
            continue
        if at < 1e11:
            at = int(at) * 1000
        rows.append((int(at), _sample_util(s)))
    if not rows:
        return None
    rows.sort()
    i = len(rows) - 1
    if rows[i][1] < busy_threshold:
        return None
    while i > 0 and rows[i - 1][1] >= busy_threshold:
        i -= 1
    return rows[i - 1][0] if i > 0 else rows[0][0]
