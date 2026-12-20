# ComfyFleet serv（节点/容器方式运行；t430 当前就是这个模式的固化版）
FROM node:24-bookworm-slim

WORKDIR /app

# 只装生产依赖（mysql2 等）
COPY package.json package-lock.json ./
RUN npm ci --omit=dev 2>/dev/null || npm install --omit=dev

COPY bin ./bin
COPY src ./src
COPY public ./public
COPY scripts ./scripts
COPY workflows ./workflows
COPY config ./config

ENV NODE_ENV=production
EXPOSE 8787

# 监听所有接口（部署时用反向代理/内网访问；容器用 host 网络也能直接 127.0.0.1:8787）
CMD ["node", "bin/cf.js", "web", "--port", "8787", "--host", "0.0.0.0"]
