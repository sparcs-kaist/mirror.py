FROM node:22-alpine

RUN apk add --no-cache nginx

COPY nginx.conf /etc/nginx/http.d/default.conf
COPY package.json package-lock.json /fixture/

EXPOSE 443

HEALTHCHECK --interval=2s --timeout=2s --retries=20 --start-period=2s \
    CMD wget --no-check-certificate -q -O /dev/null https://127.0.0.1/health

CMD ["nginx", "-g", "daemon off;"]
