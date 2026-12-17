#!/usr/bin/env python3
"""从 ComfyUI 的持久化队列数据库里恢复丢失的任务。

背景
----
ComfyUI 的队列存在内存里，进程一停就没了。但 `ComfyUI-Persistent-Queue` 插件
会把经过它的 prompt 连同**完整工作流**写进 `user/persistent_queue.sqlite3`。
ComfyUI 崩了或被 kill 之后，可以从这张表把工作流捞出来重新提交。

用法
----
1. 导出（只读，不碰 ComfyUI）：

       python3 scripts/recover-persistent-queue.py export

   导出到 `< comfyui-mcp-srv > /recovered/`，文件名 `<机器>-<id>-<prompt前8位>.json`，
   同时打印每个工作流缺哪些模型和输入文件。

2. 恢复（会往 ComfyUI 队列里塞任务）：

       python3 scripts/recover-persistent-queue.py restore

   默认只恢复 `running` / `pending` 状态的记录；`failed` 的本来就没成功过，
   除非用 `--also-failed` 才一起恢复。

3. 清理标记（恢复后调用，避免插件启用时重复提交）：

       python3 scripts/recover-persistent-queue.py mark-restored

参数
----
--also-failed   连 failed 状态的记录一起恢复
--dry-run       只看会提交什么，不真的提交
"""

import argparse
import glob
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request

# 两台 ComfyUI 及其持久化队列库的位置
MACHINES = {
    "5060": {
        "name": "RTX 5060 Ti",
        "url": "http://127.0.0.1:8189",
        "db": "/mnt/e/02-5060ti/user/persistent_queue.sqlite3",
    },
    "4070": {
        "name": "RTX 4070",
        "url": "http://127.0.0.1:8188",
        "db": "/mnt/e/01-4070/user/persistent_queue.sqlite3",
    },
}

OUT_DIR = "/home/fireabyss/comfyui-mcp-srv/recovered"

# 会从外部读文件的工作流节点
FILE_NODES = ("LoadImage", "LoadVideo", "LoadAudio", "LoadFile")


def is_api_format(graph):
    """判断是不是 ComfyUI /prompt 接口要的 API 格式（{节点号: {class_type, inputs}}）。"""
    if not isinstance(graph, dict) or not graph:
        return False
    values = [v for v in graph.values() if isinstance(v, dict)]
    return bool(values) and all("class_type" in v for v in values)


def describe(graph):
    """挑出工作流需要的模型和外部文件，方便人工判断能不能跑。"""
    models, files = [], []
    for node in graph.values():
        if not isinstance(node, dict):
            continue
        cls = node.get("class_type", "")
        inputs = node.get("inputs") or {}
        if cls in ("CheckpointLoaderSimple", "UNETLoader", "VAELoader", "CLIPLoader"):
            for key in ("ckpt_name", "unet_name", "vae_name", "clip_name"):
                if inputs.get(key):
                    models.append("%s:%s" % (cls, inputs[key]))
                    break
        if any(k in cls for k in FILE_NODES):
            for key, value in inputs.items():
                if isinstance(value, str) and value:
                    files.append("%s:%s" % (cls, value))
                    break
    return models, files


def read_rows(db_path):
    if not os.path.exists(db_path):
        return []
    conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    rows = conn.execute(
        "SELECT id, prompt_id, status, created_at, workflow FROM queue_items ORDER BY id"
    ).fetchall()
    conn.close()
    return rows


def parse_graph(raw):
    try:
        graph = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return graph if is_api_format(graph) else None


def cmd_export(args):
    os.makedirs(OUT_DIR, exist_ok=True)
    total = 0
    for tag, cfg in MACHINES.items():
        print("=== %s（%s）===" % (cfg["name"], cfg["db"]))
        for wid, prompt_id, status, created, raw in read_rows(cfg["db"]):
            graph = parse_graph(raw)
            if graph is None:
                print("  id=%s %s  工作流格式不对，跳过" % (wid, status))
                continue
            out = os.path.join(OUT_DIR, "%s-%s-%s.json" % (tag, wid, prompt_id[:8]))
            with open(out, "w", encoding="utf-8") as fh:
                json.dump(graph, fh, ensure_ascii=False)
            models, files = describe(graph)
            print("  id=%s %-8s %s  节点=%d" % (wid, status, created[:19], len(graph)))
            print("     模型: %s" % (", ".join(models) if models else "无"))
            print("     外部文件: %s" % (", ".join(files) if files else "无"))
            print("     -> %s" % os.path.basename(out))
            total += 1
    print("\n共导出 %d 个工作流到 %s" % (total, OUT_DIR))
    return 0


def cmd_restore(args):
    want_status = ("running", "pending")
    if args.also_failed:
        want_status = want_status + ("failed",)
    ok, fail, skipped = 0, 0, 0
    for tag, cfg in MACHINES.items():
        print("=== %s ===" % cfg["name"])
        for wid, prompt_id, status, created, raw in read_rows(cfg["db"]):
            if status not in want_status:
                continue
            graph = parse_graph(raw)
            if graph is None:
                print("  跳过 id=%s：工作流格式不对" % wid)
                skipped += 1
                continue
            if args.dry_run:
                print("  [试运行] id=%s %s -> 将提交 %d 节点" % (wid, status, len(graph)))
                continue
            body = json.dumps({"prompt": graph, "client_id": "comfyfleet-recover"}).encode()
            req = urllib.request.Request(
                cfg["url"] + "/prompt", data=body, headers={"Content-Type": "application/json"}
            )
            try:
                with urllib.request.urlopen(req, timeout=25) as resp:
                    data = json.loads(resp.read())
                print("  OK   id=%s -> prompt_id=%s" % (wid, data.get("prompt_id")))
                ok += 1
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode(errors="replace")[:200]
                print("  失败 id=%s: %s %s" % (wid, exc.code, detail))
                fail += 1
            except Exception as exc:  # noqa: BLE001 - 网络异常种类多，统一报出来
                print("  失败 id=%s: %s" % (wid, exc))
                fail += 1
    if not args.dry_run:
        print("\n恢复完成：成功 %d，失败 %d，跳过 %d" % (ok, fail, skipped))
    return 0


def cmd_mark_restored(args):
    for tag, cfg in MACHINES.items():
        if not os.path.exists(cfg["db"]):
            continue
        conn = sqlite3.connect(cfg["db"])
        rows = conn.execute(
            "SELECT id FROM queue_items WHERE status IN ('running','pending')"
        ).fetchall()
        for (wid,) in rows:
            conn.execute(
                "UPDATE queue_items SET status=?, error=? WHERE id=?",
                ("restored", "已由 ComfyFleet 重新提交，勿重复", wid),
            )
        conn.commit()
        conn.close()
        print("%s 已标记 %d 条为 restored" % (cfg["name"], len(rows)))
    return 0


def main():
    parser = argparse.ArgumentParser(description="ComfyUI 持久化队列恢复工具")
    parser.add_argument("action", choices=["export", "restore", "mark-restored"])
    parser.add_argument("--also-failed", action="store_true", help="连 failed 状态的记录一起恢复")
    parser.add_argument("--dry-run", action="store_true", help="只看不提交")
    args = parser.parse_args()

    if args.action == "export":
        return cmd_export(args)
    if args.action == "restore":
        return cmd_restore(args)
    return cmd_mark_restored(args)


if __name__ == "__main__":
    sys.exit(main())
