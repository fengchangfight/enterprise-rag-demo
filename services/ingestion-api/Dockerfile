FROM golang:alpine AS builder

ENV GOPROXY=https://goproxy.cn,direct

WORKDIR /app

COPY go.mod go.sum* ./
RUN go mod download

COPY . .
RUN CGO_ENABLED=0 GOOS=linux go build -o /ingestion-api .

FROM alpine:3.20

RUN apk add --no-cache ca-certificates tzdata curl

COPY --from=builder /ingestion-api /usr/local/bin/ingestion-api

EXPOSE 8100

HEALTHCHECK --interval=10s --timeout=5s --retries=5 \
    CMD curl -f http://localhost:8100/health || exit 1

ENTRYPOINT ["/usr/local/bin/ingestion-api"]
