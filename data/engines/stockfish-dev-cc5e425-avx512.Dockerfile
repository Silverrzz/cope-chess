FROM gcc:14.3.0-bookworm AS builder

WORKDIR /build

ADD --checksum=sha256:684d0e60e71dc6a995cc5026fa623d46b96ae52931894609e981914cf3dd3d94 https://tests.stockfishchess.org/api/nn/nn-684d0e60e71d.nnue /build/src/nn-684d0e60e71d.nnue
COPY . .

RUN make -C src -j"$(nproc)" profile-build \
        ARCH=x86-64-avx512icl \
        COMP=gcc \
        ENV_CXXFLAGS="-march=icelake-client -mtune=generic" \
        ENV_LDFLAGS="-static" \
    && install -Dm755 src/stockfish /opt/cope/engine \
    && strip /opt/cope/engine

FROM scratch

WORKDIR /opt/cope
COPY --from=builder /opt/cope/engine ./engine

ENTRYPOINT ["./engine"]
