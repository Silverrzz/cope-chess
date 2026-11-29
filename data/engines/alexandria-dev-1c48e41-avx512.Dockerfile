FROM gcc:14.3.0-bookworm AS builder

WORKDIR /build
COPY . .
ADD --checksum=sha256:47caf8fc33a5a1dca59d0177cb423afdfb721c4c8e11ff21c5ee2fded0a06216 https://github.com/PGG106/Alexandria-networks/releases/download/net17/nn.net /build/nn.net

RUN make -j"$(nproc)" build=x86-64-avx512 FLAGS="-pthread -static" \
    && install -Dm755 Alexandria /opt/cope/engine \
    && strip /opt/cope/engine

FROM scratch

WORKDIR /opt/cope
COPY --from=builder /opt/cope/engine ./engine

ENTRYPOINT ["./engine"]
