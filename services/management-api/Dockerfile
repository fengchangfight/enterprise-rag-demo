FROM golang:alpine AS builder

ENV GOPROXY=https://goproxy.cn,direct

WORKDIR /app

COPY go.mod go.sum* ./
RUN go mod download

COPY . .
RUN CGO_ENABLED=0 GOOS=linux go build -o /management-api .

FROM alpine:3.20

RUN apk add --no-cache ca-certificates tzdata curl

COPY --from=builder /management-api /usr/local/bin/management-api

EXPOSE 8300

HEALTHCHECK --interval=10s --timeout=5s --retries=5 \
    CMD curl -f http://localhost:8300/health || exit 1

ENTRYPOINT ["/usr/local/bin/management-api"]
