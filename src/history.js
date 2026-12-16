/**
 * 历史任务的持久化。
 *
 * 上游把批次只放在内存的 Map 里，保留最后 12 条，进程一重启就全没了 ——
 * 这让「历史任务」这个基本诉求无法满足。这里把每个结束的批次追加进一个
 * JSONL 文件（一行一条，便于追加和流式读取），启动时再读回来。
 *
 * 选择 JSONL 而不是单个 JSON 数组，是因为追加不需要重写整个文件：
 * 跑几百个任务之后文件会很大，每次落盘都全量重写的代价不可接受。
 */

import fs from 'node:fs';
import path from 'node:path';

/** 最多保留的批次条数，超出后按先进先出裁剪。 */
const MAX_RECORDS = 500;

/**
 * @param {string} filePath JSONL 文件路径
 */
export class HistoryStore {
  constructor(filePath) {
    this.filePath = filePath;
    this.records = [];
    this.load();
  }

  /** 启动时把已有记录读回内存；文件损坏时宁可丢历史也不能让服务起不来。 */
  load() {
    this.records = [];
    let raw;
    try {
      raw = fs.readFileSync(this.filePath, 'utf8');
    } catch {
      return; // 文件还不存在，第一次运行
    }
    for (const line of raw.split('\n')) {
      const text = line.trim();
      if (!text) continue;
      try {
        this.records.push(JSON.parse(text));
      } catch {
        /* 跳过损坏的行，其余记录照常保留 */
      }
    }
    if (this.records.length > MAX_RECORDS) {
      this.records = this.records.slice(-MAX_RECORDS);
    }
  }

  /**
   * 追加一条历史记录。
   * @param {object} record 批次摘要
   */
  append(record) {
    const entry = { ...record, recordedAt: Date.now() };
    this.records.push(entry);
    if (this.records.length > MAX_RECORDS) {
      // 超出上限时裁剪内存并整体重写，避免文件无限增长
      this.records = this.records.slice(-MAX_RECORDS);
      this.rewrite();
    } else {
      this.appendLine(entry);
    }
    return entry;
  }

  appendLine(entry) {
    try {
      fs.mkdirSync(path.dirname(this.filePath), { recursive: true });
      fs.appendFileSync(this.filePath, `${JSON.stringify(entry)}\n`, 'utf8');
    } catch {
      /* 写历史失败不该影响正在跑的任务 */
    }
  }

  rewrite() {
    try {
      fs.mkdirSync(path.dirname(this.filePath), { recursive: true });
      const text = this.records.map((r) => JSON.stringify(r)).join('\n');
      fs.writeFileSync(this.filePath, `${text}\n`, 'utf8');
    } catch {
      /* 同上：历史落盘失败不影响主流程 */
    }
  }

  /** 最近 n 条，最新的在前。 */
  recent(limit = 50) {
    return this.records.slice(-limit).reverse();
  }

  /** 按批次 id 精确查找。 */
  find(batchId) {
    return this.records.find((r) => r.batchId === batchId) || null;
  }
}
