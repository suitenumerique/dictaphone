# ---- Front-end image ----
# Browser assets are architecture-independent. Build them natively to avoid
# running Node, TypeScript, Vite and PostHog under QEMU for ARM64 images.
FROM --platform=$BUILDPLATFORM node:24-alpine AS frontend-deps

WORKDIR /home/frontend/

COPY ./src/frontend/.npmrc ./.npmrc
COPY ./src/frontend/package.json ./package.json
COPY ./src/frontend/package-lock.json ./package-lock.json

RUN npm ci

COPY .dockerignore ./.dockerignore
COPY ./src/frontend/ .

# ---- Front-end builder image ----
FROM frontend-deps AS dictaphone-builder

WORKDIR /home/frontend

ENV VITE_APP_TITLE="Transcripts"
ENV VITE_BUILD_SOURCEMAP="true"

RUN npm run build

# Inject PostHog sourcemap metadata into the built assets
# This metadata is essential for correctly mapping errors to source maps in production
RUN set -e && \
    npx @posthog/cli@0.4.8 sourcemap inject --directory ./dist/assets

# ---- Front-end image ----
FROM nginx/nginx-unprivileged:alpine3.24 AS frontend-production

USER root
# Require the Alpine 3.24 fixes for CVE-2026-140044 and CVE-2026-4738.
RUN apk add --no-cache --upgrade 'busybox>=1.37.0-r32' 'zlib>=1.4-r0' \
    && apk update && apk upgrade libssl3 \
    libcrypto3 \
    libxml2>=2.12.7-r2 \
    libxslt>=1.1.39-r2 \
    libexpat>=2.7.2-r0 \
    libpng>=1.6.53-r0 \
    && apk del curl

USER nginx

# Un-privileged user running the application
ARG DOCKER_USER
USER ${DOCKER_USER}

COPY --from=dictaphone-builder \
    /home/frontend/dist \
    /usr/share/nginx/html

COPY ./src/frontend/default.conf /etc/nginx/conf.d
COPY ./docker/files/usr/local/bin/entrypoint /usr/local/bin/entrypoint

ENTRYPOINT [ "/usr/local/bin/entrypoint" ]

CMD ["nginx", "-g", "daemon off;"]
