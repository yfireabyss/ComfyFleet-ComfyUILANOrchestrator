# ComfyFleet 部署

## serv 容器运行（推荐）

t430 上的 serv 一直以容器方式运行（node:24-bookworm-slim，host 网络）。
固化配置：

```bash
# 在仓库根目录（t430: /home/fireabyss/comfyfleet-dev）
docker compose -f deploy/docker-compose.yml up -d --build
```

- `config/`（nodes.json、mysql.json、worker-signing-key.json）挂载宿主目录，不进镜像
- `worker-releases/`（worker 发布包 + 签名清单）挂载宿主目录
- `history/`、`jobs/`、`uploads/` 挂载宿主目录
- host 网络：容器内 `127.0.0.1:3306` 连宿主 MySQL；外部访问 `宿主机:8787`
- 旧的 `deploy/comfyfleet.service`（systemd 直接跑 node）已不是当前方式
