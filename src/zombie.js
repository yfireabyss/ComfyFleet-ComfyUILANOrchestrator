/**
 * 僵尸任务（zombie）检测与清理。
 *
 * 「僵尸」指 ComfyUI 队列里那些已经没人管的任务：可能是上一轮跑挂之后残留的，
 * 也可能是 ComfyUI 被外部重启前没清掉的。它们占着队列位、让新任务排在后面，
 * 在界面上却看不到，用户唯一的感受就是「怎么不动了」。
 *
 * 上游的 stallTimeout 只管「我们自己派出去、正在执行」的任务，管不到这类残留，
 * 所以这里单独做一层：把 ComfyUI 队列里的 prompt 和 ComfyFleet 自己追踪的
 * inflight 对一遍，差集就是僵尸。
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
 * 找出一台机器上的僵尸任务。
 *
 * @param {object} client  ComfyClient 实例
 * @param {Set<string>} tracked ComfyFleet 正在追踪的 promptId 集合
 * @returns {Promise<{zombies: object[], running: object[], pending: object[]}>}
 */
export async function findZombies(client, tracked) {
  const data = await client.getJson('/queue', { timeout: Math.min(client.timeout ?? 15000, 15000) });
  const running = (Array.isArray(data.queue_running) ? data.queue_running : [])
    .map(parseQueueEntry)
    .filter(Boolean);
  const pending = (Array.isArray(data.queue_pending) ? data.queue_pending : [])
    .map(parseQueueEntry)
    .filter(Boolean);

  // 只要不在 tracked 里就是僵尸 —— 无论它是我们上次留下的还是别人塞进来的。
  const zombies = [...running, ...pending].filter((item) => !tracked.has(item.promptId));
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
  if (zombies.some((z) => z.number >= 0)) {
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
