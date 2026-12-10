ARG RUNTIME_IMAGE=ghcr.io/hivemagnus/hive-node-runtime:26.15.0-1@sha256:c552e2e4c18ebaffe176d2baf6e1fc8165b8e327161f5595949b374f764b10c5
FROM node:24.22.3-bookworm-slim@sha256:dc26ae92c9fb15cf6b1d63e20f0944b2efe0f115b20e00be48fb23fceb061c54 AS build
WORKDIR /app
COPY package.json package-lock.json tsconfig.base.json ./
COPY packages ./packages
RUN npm ci --ignore-scripts && npm run build

FROM node:24.22.3-bookworm-slim@sha256:dc26ae92c9fb15cf6b1d63e20f0944b2efe0f115b20e00be48fb23fceb061c54 AS runtime-dependencies
ENV NODE_ENV=production
WORKDIR /app
COPY --from=build /app/package.json /app/package-lock.json ./
COPY --from=build /app/packages ./packages
RUN npm ci --omit=dev --ignore-scripts && npm cache clean --force

FROM ${RUNTIME_IMAGE}
ENV NODE_ENV=production
WORKDIR /app
COPY --from=runtime-dependencies /app /app
# Inside a container the service listens on the container's own interface; which host
# address reaches it is decided by the port mapping or the container network.
ENV EMBERFOLD_ALLOW_NON_LOOPBACK=true
USER node
EXPOSE 8096
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s CMD node -e "fetch('http://127.0.0.1:8096/healthz').then(response=>process.exit(response.ok?0:1)).catch(()=>process.exit(1))"
CMD ["node", "packages/cli/dist/index.js", "serve", "--config", "/config/service.json"]
