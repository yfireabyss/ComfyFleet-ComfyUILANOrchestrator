/**
 * 僵尸任务（zombie）检测与清理。
 *
 * 「僵尸」指 ComfyUI 队列里那些**卡住不动、谁也等不到结果**的任务：可能是上一轮
 * 跑挂之后残留的，也可能是 ComfyUI 被外部重启前没清掉的。它们占着队列位、让新任务
 * 排在后面，在界面上却看不到，用户唯一的感受就是「怎么不动了」。
 *
 * ⚠ 判定标准（2026-12-17 修正）
 * ---------------------------------
 * 旧逻辑是「队列里有、但 ComfyFleet 没在追踪 → 就是僵尸」。这个标准太宽，把所有
 * 不是 ComfyFleet 提交的任务都误判成僵尸了 —— 用户手动在 ComfyUI 界面提交的、
 * 别的工具提交的、换个 client_id 提交的，全被标红。实际用起来「僵尸」满屏，
 * 反而看不出真正该清的东西。
 *
 * 新标准是「**卡住**」，要同时满足：
 *   1. ComfyFleet 没在追踪它（没人给它发通知、没人认领它的结果）
 *   2. 它在队列里**长时间没有变化**
 *      - 正在执行的：状态和进度一直不动，超过阈值（默认 10 分钟）
 *      - 排队等待的：这台机器上没有任何任务在跑，它永远等不到开始
 * 这样正常在跑的任务、你手动提交的任务都不会被误伤，只有真正僵死的才被标出来。
 *
 * 判定依据的状态快照由 ZombieWatcher 维护 —— 它记住每个 prompt 上次看到的样子，
 * 只有「变了」才刷新时间戳，这样「一直不动」和「刚提交」才能区分开。
 */

/** 队列项在 ComfyUI 里的结构：[number, prompt_id, prompt, extra_data, outputs_to_execute] */
function parseQueueEntry(entry) {
  if (!Array.isArray(entry)) return null;
  const promptId = String(entry[1] ?? '');
  if (!promptId) return null;
  const extra = entry[3] && typeof entry[3] === 'object' ? entry[3] : {};
  return {
    promptId,
    number: Number(entry[0]) || 0,
    // ComfyFleet 提交任务时会带 comfyfleet 标记，据此区分「自己人」和「外来任务」
    owner: extra.comfyfleet ? 'comfyfleet' : 'external',
    workflow: extra.comfyfleet?.workflow || '',
  };
}

/**
 * 记住每个 prompt 的状态变化，用来判断「卡住」。
 *
 * 每个 prompt 记两个时间：
 * - firstSeen：第一次在队列里看到它
 * - lastChange：状态或队列位置**发生变化**的时刻
 *
 * 「一直不动」= now - lastChange 超过阈值。
 * 「刚提交还没轮到」= lastChange 很近，不会被误判。
 */
export class ZombieWatcher {
  constructor({ staleAfter = 600000 } = {}) {
    // staleAfter 毫秒。默认 10 分钟 —— 正常的 SDXL 出图也就几十秒到几分钟，
    // 超过 10 分钟还在同一个位置没动，基本可以确定卡死了。
    this.staleAfter = staleAfter;
    this.snapshots = new Map(); // promptId -> { firstSeen, lastChange, status, number }
  }

  /**
   * 看一遍某台机器的队列，更新快照并给出僵尸判定。
   *
   * @param {object[]} running  正在执行的队列项（已 parseQueueEntry）
   * @param {object[]} pending  排队等待的队列项
   * @param {Set<string>} tracked ComfyFleet 正在追踪的 promptId
   * @param {number} now 当前时间戳
   * @returns {object[]} 僵尸列表
   */
  judge(running, pending, tracked, now = Date.now()) {
    // 这台机器上正在跑的东西。非空说明机器是活的，排队中的任务是在正常等待。
    const machineBusy = running.length > 0;

    const candidates = [];
    for (const item of running) candidates.push({ item, kind: 'running' });
    for (const item of pending) candidates.push({ item, kind: 'pending' });

    const zombies = [];
    for (const { item, kind } of candidates) {
      // 自己追踪的一律不算 —— 它们有通知、有超时兜底
      if (tracked.has(item.promptId)) {
        this.snapshots.delete(item.promptId);
        continue;
      }

      const prev = this.snapshots.get(item.promptId);
      let lastChange;
      if (!prev) {
        // 第一次看到：假定刚刚提交过，给它完整的观察期
        lastChange = now;
        this.snapshots.set(item.promptId, { firstSeen: now, lastChange, status: kind, number: item.number });
      } else {
        const changed = prev.status !== kind || prev.number !== item.number;
        lastChange = changed ? now : prev.lastChange;
        this.snapshots.set(item.promptId, { firstSeen: prev.firstSeen, lastChange, status: kind, number: item.number });
      }

      const idleFor = now - lastChange;

      if (kind === 'running') {
        // 正在跑但长时间没动静 → 卡死
        if (idleFor >= this.staleAfter) {
          zombies.push({ ...item, kind, idleSeconds: Math.round(idleFor / 1000), reason: '执行中长时间无变化' });
        }
      } else if (!machineBusy) {
        // 排队中，但机器上一个任务都没在跑 → 它永远等不到开始
        if (idleFor >= this.staleAfter) {
          zombies.push({ ...item, kind, idleSeconds: Math.round(idleFor / 1000), reason: '机器空闲，它却一直排不上' });
        }
      }
    }

    // 清理已经不在队列里的快照，避免内存无限增长
    const alive = new Set(candidates.map((c) => c.item.promptId));
    for (const key of [...this.snapshots.keys()]) {
      if (!alive.has(key) && !tracked.has(key)) this.snapshots.delete(key);
    }

    return zombies;
  }

  /** 清掉某台机器的全部观察记录（机器被移除或重启时用）。 */
  forget(promptIds = []) {
    for (const id of promptIds) this.snapshots.delete(id);
  }
}

// 进程内共用的观察器：跨请求记住每个 prompt 的状态
export const zombieWatcher = new ZombieWatcher();

/** 卡多久才算僵尸（毫秒）。服务端可以按需覆盖。 */
export const ZOMBIE_STALE_AFTER = 600000;

/**
 * 找出一台机器上的僵尸任务。
 *
 * @param {object} client  ComfyClient 实例
 * @param {Set<string>} tracked ComfyFleet 正在追踪的 promptId 集合
 * @param {object} [options]
 * @param {ZombieWatcher} [options.watcher] 观察器，默认用进程内共用的
 * @param {number} [options.now] 当前时间戳，测试用
 * @returns {Promise<{zombies: object[], running: object[], pending: object[]}>}
 */
export async function findZombies(client, tracked, options = {}) {
  const watcher = options.watcher || zombieWatcher;
  const now = options.now ?? Date.now();
  const data = await client.getJson('/queue', { timeout: Math.min(client.timeout ?? 15000, 15000) });
  const running = (Array.isArray(data.queue_running) ? data.queue_running : [])
    .map(parseQueueEntry)
    .filter(Boolean);
  const pending = (Array.isArray(data.queue_pending) ? data.queue_pending : [])
    .map(parseQueueEntry)
    .filter(Boolean);

  const zombies = watcher.judge(running, pending, tracked, now);
  return { zombies, running, pending };
}

/**
 * 清理僵尸任务：先把待执行的从队列里删掉，再中断正在跑的那个。
 *
 * @param {object} client ComfyClient 实例
 * @param {object[]} zombies findZombies 的结果
 * @param {(msg: string) => void} [log]
 * @returns {Promise<{cleared: number, interrupted: boolean, errors: string[]}>}
 */
export async function clearZombies(client, zombies, log = () => {}) {
  const errors = [];
  let cleared = 0;
  let interrupted = false;

  const pendingIds = zombies.map((z) => z.promptId).filter(Boolean);
  if (pendingIds.length) {
    try {
      // ComfyUI 的 POST /queue 带 delete 列表可精确删除待执行项。
      await client.request('POST', '/queue', { json: { delete: pendingIds } });
      cleared = pendingIds.length;
      log(`已从队列移除 ${cleared} 个僵尸任务`);
    } catch (err) {
      errors.push(`清理队列失败：${err.message}`);
    }
  }

  // 正在执行的那个只能靠 interrupt 打断 —— ComfyUI 一次只跑一个。
  if (zombies.some((z) => z.kind === 'running')) {
    try {
      await client.interrupt();
      interrupted = true;
      log('已中断正在执行的僵尸任务');
    } catch (err) {
      errors.push(`中断失败：${err.message}`);
    }
  }

  return { cleared, interrupted, errors };
}
