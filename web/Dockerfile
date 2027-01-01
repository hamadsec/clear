# Stage 1 builds the page; only its output (dist/) reaches the image.
FROM node:24.24.0-alpine3.25 AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY index.html tsconfig.json vite.config.ts ./
COPY src ./src
COPY public ./public
RUN npm run build

FROM caddy:2.11.9-alpine
ARG CLEAR_VERSION=0.4.8
# The image's caddy binary carries a file capability (bind to low ports). With every
# capability dropped and no-new-privileges, the kernel refuses to run such a file, so a plain
# copy (no capability) replaces it; Clear listens on 8080 and needs none.
RUN cp /usr/bin/caddy /usr/bin/caddy.plain \
    && mv /usr/bin/caddy.plain /usr/bin/caddy \
    && case "$CLEAR_VERSION" in *[!0-9A-Za-z.+-]*|"") echo "bad CLEAR_VERSION" >&2; exit 1;; esac
COPY Caddyfile /etc/caddy/Caddyfile
COPY --from=build /app/dist/ /srv/
RUN sed -i "s/__CLEAR_VERSION__/${CLEAR_VERSION}/g" /srv/index.html \
    && grep -q "Version ${CLEAR_VERSION}<" /srv/index.html \
    && caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
USER 10001
