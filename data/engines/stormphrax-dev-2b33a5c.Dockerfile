FROM silkeh/clang:18-bookworm AS builder

WORKDIR /build

ADD --checksum=sha256:005d52d8f5a2058c1beab37ef99050de3305d28b8e775ae36c742e227591e9fd https://github.com/Ciekce/stormphrax-nets/releases/download/net093_255_128_q6/net093_255_128_q6.nnue /build/net093_255_128_q6.nnue
COPY . .

RUN make -j"$(nproc)" avx2-bmi2 \
        EXE=stormphrax \
        LDFLAGS="-pthread -fuse-ld=lld -static" \
    && install -Dm755 stormphrax /opt/cope/engine \
    && strip /opt/cope/engine

FROM scratch

WORKDIR /opt/cope
COPY --from=builder /opt/cope/engine ./engine

ENTRYPOINT ["./engine"]
