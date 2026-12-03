FROM gcc:14.3.0-bookworm AS builder

WORKDIR /build
COPY . .
ADD --checksum=sha256:26cc34cc2f8df06d2c0c0cc0c2fade6cd354326c5c73e363fa6284d3e3362b16 https://github.com/gab8192/Obsidian-nets/releases/download/nets/net87perm.bin /build/net87perm.bin

RUN sed -i '/^FLAGS = /s/$/ -static/' Makefile \
    && make -j"$(nproc)" nopgo build=avx2-pext EVALFILE=net87perm.bin \
    && install -Dm755 Obsidian /opt/cope/engine

FROM scratch

WORKDIR /opt/cope
COPY --from=builder /opt/cope/engine ./engine

ENTRYPOINT ["./engine"]
