FROM golang:1.22-alpine AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY main.go ./
RUN CGO_ENABLED=0 go build -o /asynq_bench main.go

FROM alpine:3.20
COPY --from=build /asynq_bench /usr/local/bin/asynq_bench
ENTRYPOINT ["/usr/local/bin/asynq_bench"]
