# Stage 1: Build static React + Vite bundle (Node.js is discarded in final image)
FROM node:20-alpine AS builder

WORKDIR /build

COPY codebase/frontend/package.json codebase/frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund

COPY codebase/frontend/ ./

ARG VITE_API_BASE_URL=""
ENV VITE_API_BASE_URL=${VITE_API_BASE_URL}

RUN npm run build

# Stage 2: Lightweight Nginx reverse proxy + static file server
FROM nginx:1.27-alpine

RUN mkdir -p /var/log/scenarigo-nginx \
    && chown -R nginx:nginx /var/log/scenarigo-nginx

COPY infra/nginx/default.conf /etc/nginx/conf.d/default.conf
COPY --from=builder /build/dist /usr/share/nginx/html

EXPOSE 80

CMD ["nginx", "-g", "daemon off;"]
