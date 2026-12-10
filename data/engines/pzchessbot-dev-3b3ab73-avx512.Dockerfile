FROM gcc:14.3.0-bookworm AS builder

WORKDIR /build
COPY . .
ADD --checksum=sha256:7065b995c1f31524d076ba6964ea7ed07fbbc852c1df271a2910a7e61de09081 https://github.com/kevlu8/PZChessBot-Networks/releases/download/pznet66/nnue.bin /build/nnue.bin

RUN make -j"$(nproc)" vnni \
        CXX=g++ \
        VERSION=dev-3b3ab73-avx512 \
        NUMA_NODES=1 \
        LDFLAGS="-static -static-libgcc -static-libstdc++ -Wl,-z,stack-size=8388608" \
    && install -Dm755 pzchessbot /opt/cope/engine \
    && install -Dm644 LICENSE /opt/cope/LICENSE \
    && install -Dm644 Pyrrhic/LICENSE /opt/cope/licenses/Pyrrhic \
    && strip /opt/cope/engine

FROM scratch

WORKDIR /opt/cope
COPY --from=builder /opt/cope/ ./

ENTRYPOINT ["./engine"]
