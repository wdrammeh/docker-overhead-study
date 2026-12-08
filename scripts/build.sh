#!/usr/bin/env bash
# Build the static binary once, seed the database, build the Docker image.
set -euo pipefail
cd "$(dirname "$0")/.."
export PATH="$PATH:/snap/bin"

go mod tidy                      # resolves modernc.org/sqlite, writes go.sum
mkdir -p bin data
CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o bin/api .
./bin/api -seed -db "$PWD/data/items.db"
docker build -t dockerbench-api:latest .

echo
echo "binary sha256: $(sha256sum bin/api | cut -d' ' -f1)"
ldd bin/api 2>&1 | head -n1   # expect: "not a dynamic executable"
