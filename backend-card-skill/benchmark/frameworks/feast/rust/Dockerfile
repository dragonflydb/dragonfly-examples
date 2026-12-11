FROM rust:1.85-slim AS build
WORKDIR /src
COPY Cargo.toml Cargo.lock* ./
COPY src ./src
RUN cargo build --release

FROM debian:bookworm-slim
COPY --from=build /src/target/release/feast_bench /usr/local/bin/feast_bench
ENTRYPOINT ["/usr/local/bin/feast_bench"]
