# Go images bake the binary at build time. The runtime stage keeps the
# binary only; editable source stays on the host under source_dest.
# `isuctl sync-down` copies that host tree when the container has no source.
# `isuctl deploy` replaces ./src with `git archive` of --branch, then
# `docker compose build` + `up -d --wait`.
FROM golang:1.23-bookworm AS build
WORKDIR /src
COPY src/ ./
RUN if [ -f go.mod ]; then \
      go build -o /out/app .; \
    else \
      printf '#!/bin/sh\nexec sleep infinity\n' > /out/app && chmod +x /out/app; \
    fi

FROM debian:bookworm-slim
COPY --from=build /out/app /app/app
WORKDIR /app
EXPOSE 8080
CMD ["/app/app"]
