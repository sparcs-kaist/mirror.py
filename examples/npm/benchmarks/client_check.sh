#!/bin/sh
set -eu

if [ "$#" -ne 1 ]; then
    echo "usage: client_check.sh SAMPLE_DIRECTORY" >&2
    exit 2
fi

sample_dir=$(realpath "$1")
case "$sample_dir" in
    /|/home|/home/*/.codex|/home/*/.codex/*)
        echo "unsafe sample directory: $sample_dir" >&2
        exit 2
        ;;
esac
test -f "$sample_dir/client/package-lock.official.json"
test -d "$sample_dir/publish"

run_token="$(id -u)-$(openssl rand -hex 8)"
network="mirror-npm-live-$run_token"
server="mirror-npm-server-$run_token"
client="mirror-npm-client-$run_token"
if docker network inspect "$network" >/dev/null 2>&1 || \
    docker container inspect "$server" >/dev/null 2>&1 || \
    docker container inspect "$client" >/dev/null 2>&1; then
    echo "refusing to reuse existing Docker resources for $run_token" >&2
    exit 1
fi
cleanup() {
    docker rm -f "$client" "$server" >/dev/null 2>&1 || true
    docker network rm "$network" >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

cert_dir="$sample_dir/tls"
home_dir="$sample_dir/client-home"
mkdir -p "$cert_dir" "$home_dir"
chmod 0700 "$home_dir"
openssl req -x509 -newkey rsa:2048 -nodes -days 1 \
    -subj /CN=mirror.test -addext subjectAltName=DNS:mirror.test \
    -keyout "$cert_dir/key.pem" -out "$cert_dir/cert.pem" >/dev/null 2>&1

script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
docker network create --internal "$network" >/dev/null
docker run -d --name "$server" --network "$network" --network-alias mirror.test \
    -v "$sample_dir/publish:/srv/publish/npm:ro" \
    -v "$cert_dir:/etc/nginx/tls:ro" \
    -v "$script_dir/nginx.conf:/etc/nginx/nginx.conf:ro" \
    nginx:stable-alpine >/dev/null

docker run --name "$client" --network "$network" \
    --user "$(id -u):$(id -g)" \
    -v "$sample_dir/client:/work" -v "$cert_dir/cert.pem:/tls/ca.pem:ro" \
    -v "$home_dir:/client-home" -w /work -e HOME=/client-home \
    -e NODE_EXTRA_CA_CERTS=/tls/ca.pem \
    -e npm_config_registry=https://mirror.test/npm/ \
    -e npm_config_update_notifier=false \
    node:22-alpine sh -ec '
        rm -rf node_modules cache-install cache-ci
        rm -f package-lock.json
        npm view once version > view-unscoped.txt
        npm view @types/is-number version > view-scoped.txt
        npm install --cache ./cache-install --ignore-scripts --no-audit
        npm ls --depth=0 --json > npm-ls-install.json
        cp package-lock.json package-lock.mirror.json
        node -e '\''
            const lock = require("./package-lock.mirror.json");
            for (const [path, value] of Object.entries(lock.packages)) {
                if (path && value.resolved && !value.resolved.startsWith("https://mirror.test/npm/")) {
                    throw new Error(`unexpected resolved URL: ${value.resolved}`);
                }
            }
        '\''
        rm -rf node_modules
        cp package-lock.official.json package-lock.json
        npm ci --cache ./cache-ci --ignore-scripts --no-audit
        cmp package-lock.official.json package-lock.json
        npm ls --depth=0 --json > npm-ls-ci.json
        node -e '\''
            const expected = require("./package.json").dependencies;
            for (const file of ["npm-ls-install.json", "npm-ls-ci.json"]) {
                const installed = require(`./${file}`).dependencies;
                for (const [name, version] of Object.entries(expected)) {
                    if (!installed[name] || installed[name].version !== version) {
                        throw new Error(`${file}: expected ${name}@${version}`);
                    }
                }
            }
        '\''
        node --version > node-version.txt
        npm --version > npm-version.txt
    '

docker logs "$server" > "$sample_dir/request-paths.log" 2>&1
if grep -En 'registry\.npmjs\.org|CONNECT |http://' "$sample_dir/request-paths.log"; then
    echo "unexpected upstream request in static server log" >&2
    exit 1
fi
if ! awk '/"GET \/npm\// && $9 != 200 { print; failed=1 } END { exit failed }' \
    "$sample_dir/request-paths.log"; then
    echo "npm client received a non-successful mirror response" >&2
    exit 1
fi
grep -F 'GET /npm/once HTTP/1.1" 200' "$sample_dir/request-paths.log" >/dev/null
grep -F 'GET /npm/@types%2fis-number HTTP/1.1" 200' "$sample_dir/request-paths.log" >/dev/null
grep -F 'GET /npm/@sindresorhus/is/-/is-8.1.0.tgz HTTP/1.1" 200' \
    "$sample_dir/request-paths.log" >/dev/null

client_image=$(docker inspect "$client" --format '{{.Config.Image}}')
printf '%s\n' "$client_image" > "$sample_dir/client-image.txt"
