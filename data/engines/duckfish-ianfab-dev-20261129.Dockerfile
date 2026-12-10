FROM gcc:14.3.0-bookworm AS builder

WORKDIR /build
COPY . .

RUN make -C src -j"$(nproc)" build \
        ARCH=x86-64-avx2 \
        COMP=gcc \
        ENV_LDFLAGS="-static" \
    && install -Dm755 src/duckfish /opt/cope/engine \
    && install -Dm644 Copying.txt /opt/cope/Copying.txt \
    && strip /opt/cope/engine

FROM scratch

WORKDIR /opt/cope
COPY --from=builder /opt/cope/ ./

ENTRYPOINT ["./engine"]
