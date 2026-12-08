# The binary is built ONCE on the host (scripts/build.sh) and copied in, so the
# native and Docker runs execute the byte-identical executable.
FROM scratch
COPY bin/api /api
EXPOSE 8080
ENTRYPOINT ["/api"]
CMD ["-addr", ":8080", "-db", "/data/items.db"]
