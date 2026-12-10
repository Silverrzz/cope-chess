FROM gcc:14.3.0-bookworm AS builder

WORKDIR /build
COPY . .
ADD --checksum=sha256:b0d464b07fd3e54cf1441386f141157e655e5cd00b826ad65b18205aab33cb48 https://github.com/connormcmonigle/seer-training/releases/download/0x2291e0ff/qs0x2291e0ff.bin /build/build/eval.bin

WORKDIR /build/build
RUN sed -i 's/-march=native -mtune=native/-march=x86-64-v3 -mtune=generic/; s/^LDFLAGS = -lpthread$/LDFLAGS = -static -pthread/' makefile \
    && make -j2 pgo EVALFILE=eval.bin \
    && install -Dm755 seer /opt/cope/engine \
    && strip /opt/cope/engine

FROM scratch

WORKDIR /opt/cope
COPY --from=builder /opt/cope/engine ./engine

ENTRYPOINT ["./engine"]
