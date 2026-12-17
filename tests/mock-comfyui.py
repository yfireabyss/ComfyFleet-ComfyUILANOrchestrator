"""最小的 mock ComfyUI，用来端到端验证监控 worker。

真实环境里 ComfyUI 的队列一直被真实任务占着，worker 的任务排不上，
没法稳定复现「任务跑完 → 档案落盘」这条链路。这个 mock 提供：

  GET  /system_stats   假的版本与显卡信息
  GET  /queue          假的队列（可控制有几个任务在跑）
  GET  /object_info    假的节点类型表
  GET  /history        假的历史
  WS   /ws             用标准库实现的极简 WebSocket 服务端，
                       按脚本推送执行事件（execution_start / executing /
                       progress / execution_success）

用法：
    python mock-comfyui.py --port 9999
"""

import argparse
import base64
import hashlib
import json
import os
import socket
import struct
import threading
import time

STATE = {
    "running": [],      # 运行中的 prompt_id 列表
    "pending": [],
    "history": {},
    "clients": [],
    "lock": threading.Lock(),
}

NODE_TYPES = {
    "CheckpointLoaderSimple": "CheckpointLoaderSimple",
    "CLIPTextEncode": "CLIPTextEncode",
    "EmptyLatentImage": "EmptyLatentImage",
    "KSampler": "KSampler",
    "VAEDecode": "VAEDecode",
    "SaveImage": "SaveImage",
}


# ─────────────────────────────────────────────── 极简 WebSocket

def ws_handshake(conn):
    """读 HTTP 请求，完成 WebSocket 握手。"""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(4096)
        if not chunk:
            return False
        data += chunk
    key = ""
    for line in data.decode("latin-1").split("\r\n"):
        if line.lower().startswith("sec-websocket-key:"):
            key = line.split(":", 1)[1].strip()
    accept = base64.b64encode(
        hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
    ).decode()
    conn.sendall(
        ("HTTP/1.1 101 Switching Protocols\r\n"
         "Upgrade: websocket\r\n"
         "Connection: Upgrade\r\n"
         f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode()
    )
    return True


def ws_send(conn, text):
    """发一个文本帧（不做分片，够用）。"""
    payload = text.encode()
    header = bytearray([0x81])  # FIN + text
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length < (1 << 16):
        header.append(126)
        header += struct.pack(">H", length)
    else:
        header.append(127)
        header += struct.pack(">Q", length)
    try:
        conn.sendall(bytes(header) + payload)
    except OSError:
        pass


def ws_read(conn):
    """读一帧，返回文本内容；连接断开返回 None。"""
    try:
        head = conn.recv(2)
        if len(head) < 2:
            return None
        length = head[1] & 0x7F
        if length == 126:
            length = struct.unpack(">H", conn.recv(2))[0]
        elif length == 127:
            length = struct.unpack(">Q", conn.recv(8))[0]
        data = b""
        while len(data) < length:
            chunk = conn.recv(length - len(data))
            if not chunk:
                return None
            data += chunk
        return data.decode("utf-8", "replace")
    except OSError:
        return None


# ─────────────────────────────────────────────── HTTP

def http_json(conn, status, body):
    payload = json.dumps(body).encode()
    conn.sendall(
        (f"HTTP/1.1 {status} OK\r\n"
         "Content-Type: application/json\r\n"
         f"Content-Length: {len(payload)}\r\n\r\n").encode() + payload
    )


def handle_http(conn, path):
    if path.startswith("/system_stats"):
        http_json(conn, "200 OK", {
            "system": {"comfyui_version": "0.46.0-mock", "os": "mock"},
            "devices": [{"name": "NVIDIA GeForce RTX MOCK", "vram_total": 16 * 1024 ** 3,
                         "vram_free": 8 * 1024 ** 3, "type": "cuda"}],
        })
    elif path.startswith("/queue"):
        with STATE["lock"]:
            running = [[i, pid, MOCK_GRAPH, {"client_id": "mock"}, []]
                       for i, pid in enumerate(STATE["running"])]
            pending = [[i, pid, MOCK_GRAPH, {"client_id": "mock"}, []]
                       for i, pid in enumerate(STATE["pending"])]
        http_json(conn, "200 OK", {"queue_running": running, "queue_pending": pending})
    elif path.startswith("/object_info"):
        http_json(conn, "200 OK", {
            ct: {"class_type": ct, "input": {"required": {}}} for ct in NODE_TYPES
        })
    elif path.startswith("/history"):
        with STATE["lock"]:
            http_json(conn, "200 OK", dict(STATE["history"]))
    else:
        http_json(conn, "404 Not Found", {"error": "not found"})


MOCK_GRAPH = {
    "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "mock.safetensors"}},
    "2": {"class_type": "CLIPTextEncode", "inputs": {"text": "mock"}},
    "3": {"class_type": "EmptyLatentImage", "inputs": {"width": 512, "height": 512}},
    "4": {"class_type": "KSampler", "inputs": {"steps": 20}},
    "5": {"class_type": "VAEDecode", "inputs": {}},
    "6": {"class_type": "SaveImage", "inputs": {}},
}


# ─────────────────────────────────────────────── 模拟任务

def simulate_task(conn, prompt_id):
    """按真实 ComfyUI 的事件顺序推一遍。"""
    def push(msg):
        with STATE["lock"]:
            for client in list(STATE["clients"]):
                ws_send(client, json.dumps(msg))

    push({"type": "execution_start", "data": {"prompt_id": prompt_id}})
    time.sleep(0.4)

    # 加载模型
    push({"type": "executing", "data": {"prompt_id": prompt_id, "node": "1"}})
    time.sleep(0.6)
    # 编码提示词
    push({"type": "executing", "data": {"prompt_id": prompt_id, "node": "2"}})
    time.sleep(0.3)
    # 采样：20 步，每步 0.15 秒
    push({"type": "executing", "data": {"prompt_id": prompt_id, "node": "4"}})
    for step in range(1, 21):
        push({"type": "progress", "data": {"node": "4", "value": step, "max": 20}})
        time.sleep(0.15)
    # VAE 解码
    push({"type": "executing", "data": {"prompt_id": prompt_id, "node": "5"}})
    time.sleep(0.5)
    # 保存
    push({"type": "executing", "data": {"prompt_id": prompt_id, "node": "6"}})
    time.sleep(0.2)
    push({"type": "executing", "data": {"prompt_id": prompt_id, "node": None}})
    push({"type": "execution_success", "data": {"prompt_id": prompt_id}})


def serve_conn(conn, auto_task=True):
    try:
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(4096)
            if not chunk:
                return
            data += chunk
        request = data.decode("latin-1")
        path = request.split(" ")[1] if " " in request else "/"

        if path.startswith("/ws"):
            if not ws_handshake(conn):
                return
            with STATE["lock"]:
                STATE["clients"].append(conn)
            if auto_task:
                prompt_id = "mock-task-0001"
                with STATE["lock"]:
                    STATE["running"] = [prompt_id]
                threading.Thread(target=simulate_task, args=(conn, prompt_id), daemon=True).start()
            # 保持连接
            while True:
                msg = ws_read(conn)
                if msg is None:
                    break
        else:
            handle_http(conn, path)
    except Exception:
        pass
    finally:
        with STATE["lock"]:
            if conn in STATE["clients"]:
                STATE["clients"].remove(conn)
        try:
            conn.close()
        except OSError:
            pass


def main():
    parser = argparse.ArgumentParser(description="最小 mock ComfyUI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9999)
    parser.add_argument("--no-task", action="store_true", help="不自动模拟任务")
    args = parser.parse_args()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((args.host, args.port))
    srv.listen(16)
    print(f"[mock] 监听 {args.host}:{args.port}", flush=True)

    while True:
        conn, _ = srv.accept()
        threading.Thread(target=serve_conn, args=(conn, not args.no_task), daemon=True).start()


if __name__ == "__main__":
    main()
