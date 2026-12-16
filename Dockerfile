# AI 竞技场一体化容器：包含 Node 22（Web 竞技大厅）+ Python 3（Bot/联赛调度/验证套件）
# 如需在同一容器内运行无头 Mindustry 服务端，可在构建参数启用 OpenJDK 17 并挂载 server-release.jar。
FROM node:22-bookworm-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 python3-pip ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY package.json ./
RUN npm install --omit=dev || true
COPY . .

ENV PORT=3000 \
    PYTHONIOENCODING=utf-8 \
    ARENA_TOURNAMENT_MODE=1

EXPOSE 3000 7199 7200

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD curl -fsS http://127.0.0.1:${PORT}/health || exit 1

CMD ["node", "server.js"]
