FROM node:22-slim

WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --omit=dev
COPY histogram.mjs bullmq_bench.mjs ./

ENTRYPOINT ["node", "/app/bullmq_bench.mjs"]
