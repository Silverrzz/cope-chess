FROM gcc:14.3.0-bookworm AS builder

WORKDIR /build
COPY . .
ADD --checksum=sha256:c7a2b6ca795818ee563a9d5b99ce194fbbdfabbe601eaeefe03a4f5fb4571486 https://github.com/PGG106/Alexandria-networks/releases/download/net10/nn.net /build/nn.net

RUN make -j"$(nproc)" build=x86-64-bmi2 FLAGS="-pthread -static" \
    && install -Dm755 Alexandria /opt/cope/engine \
    && strip /opt/cope/engine

FROM scratch

WORKDIR /opt/cope
COPY --from=builder /opt/cope/engine ./engine

ENTRYPOINT ["./engine"]
