#!/bin/sh
set -eu

certificate_dir=/certs
state_dir=/srv/npm-state
mkdir -p "$certificate_dir" "$state_dir"

if [ ! -s "$certificate_dir/ca.crt" ] || [ ! -s "$certificate_dir/server.crt" ] || [ ! -s "$certificate_dir/server.key" ]; then
    work_dir=$(mktemp -d)
    trap 'rm -rf "$work_dir"' EXIT
    openssl req -x509 -newkey rsa:2048 -nodes -days 30 \
        -subj '/CN=mirror.py npm integration CA' \
        -keyout "$work_dir/ca.key" -out "$certificate_dir/ca.crt" >/dev/null 2>&1
    openssl req -newkey rsa:2048 -nodes -subj '/CN=registry.npmjs.org' \
        -keyout "$certificate_dir/server.key" -out "$work_dir/server.csr" >/dev/null 2>&1
    cat > "$work_dir/extensions.cnf" <<'EOF'
subjectAltName=DNS:registry.npmjs.org,DNS:replicate.npmjs.com,DNS:mirror.test
extendedKeyUsage=serverAuth
EOF
    openssl x509 -req -days 30 -sha256 \
        -in "$work_dir/server.csr" \
        -CA "$certificate_dir/ca.crt" -CAkey "$work_dir/ca.key" -CAcreateserial \
        -extfile "$work_dir/extensions.cnf" -out "$certificate_dir/server.crt" >/dev/null 2>&1
    chmod 0644 "$certificate_dir/ca.crt" "$certificate_dir/server.crt"
    chmod 0600 "$certificate_dir/server.key"
fi

printf 'v1\n' > "$state_dir/version"
rm -f "$state_dir/deny"

exec python /server.py serve
