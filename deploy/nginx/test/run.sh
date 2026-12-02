#!/usr/bin/env bash
# Tests deploy/nginx/lightningfork.conf in the nginx the host runs (Debian 12:
# 1.22.1), against mock backends and a mock explorer, on a throwaway Docker
# network. Nothing leaves the workstation.
#
#   deploy/nginx/test/run.sh
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
NGINX_IMAGE=${NGINX_IMAGE:-nginx:1.22.1}
PYTHON_IMAGE=${PYTHON_IMAGE:-python:3-alpine}
id=lfswap-nginx-test-$$
work=$(mktemp -d)
cleanup() {
	docker rm -f "$id-mock" "$id-nginx" "$id-untrusted" >/dev/null 2>&1 || true
	docker network rm "$id" "$id-v6" >/dev/null 2>&1 || true
	rm -rf "$work"
}
trap cleanup EXIT

# Certificates: a test CA for the explorer, one nobody trusts, and the site's
cd "$work"
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=test CA" \
	-keyout ca.key -out ca.crt 2>/dev/null
openssl req -newkey rsa:2048 -nodes -subj "/CN=mempool.guide" \
	-addext "subjectAltName=DNS:mempool.guide" -keyout explorer.key -out explorer.csr 2>/dev/null
openssl x509 -req -in explorer.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 2 \
	-copy_extensions copyall -out explorer.crt 2>/dev/null
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=mempool.guide" \
	-addext "subjectAltName=DNS:mempool.guide" -keyout untrusted.key -out untrusted.crt 2>/dev/null
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=lightningfork.com" \
	-keyout site.key -out site.crt 2>/dev/null
printf 'preview:%s\n' "$(openssl passwd -apr1 test)" > htpasswd
printf 'auth_basic "preview";\nauth_basic_user_file /t/htpasswd;\n' > preview.conf
mkdir -p webapp
echo '<!doctype html><title>app</title>' > webapp/index.html
echo '{"name": "app"}' > webapp/manifest.json
mkdir -p graph/v3/node
echo '{"version": 3}' > graph/meta.json
echo '{"nodes": {}}' > graph/v3/overview.json
gzip -k graph/v3/overview.json
# What a compromised graph service might write: never served
echo '<script>alert(1)</script>' > graph/v3/evil.html
echo 'alert(1)' > graph/v3/evil.js
: > maintenance.conf
# The privacy logs: the tag script, a key, and log files the tests can read
cp "$here/../lfswap_privacy.js" .
printf 'js_var $lfswap_tag_key "%s";\n' "$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')" > tag-key.conf
mkdir -p logs-nginx logs-untrusted
chmod 777 logs-nginx logs-untrusted
# Debian's nginx loads its modules from modules-enabled; the image's does not
docker run --rm "$NGINX_IMAGE" cat /etc/nginx/nginx.conf |
	sed '1i load_module modules/ngx_http_js_module.so;' > nginx.conf
chmod -R a+rX "$work"

# The production config, pointed at the mocks
render() {
	local explorer_port=$1
	sed -e "s#/etc/letsencrypt/live/lightningfork.com/fullchain.pem#/t/site.crt#" \
		-e "s#/etc/letsencrypt/live/lightningfork.com/privkey.pem#/t/site.key#" \
		-e "s#/etc/nginx/lfswap-preview.conf#/t/preview.conf#" \
		-e "s#/etc/nginx/lfswap-maintenance.conf#/t/maintenance.conf#" \
		-e "s#/etc/ssl/certs/ca-certificates.crt#/t/ca.crt#" \
		-e "s#root /srv/lfswap/webapp;#root /t/webapp;#" \
		-e "s#root /srv/lfswap;#root /t;#" \
		-e "s#server 127.0.0.1:\(900[145]\|9010\)#server mock:\1#" \
		-e "s#set \$lfswap_explorer mempool.guide;#set \$lfswap_explorer mempool.guide:$explorer_port;#" \
		-e "s#resolver 8.8.8.8 1.1.1.1 ipv6=off valid=300s;#resolver 127.0.0.11 valid=10s;#" \
		-e "s#/etc/nginx/njs/lfswap_privacy.js#/t/lfswap_privacy.js#" \
		-e "s#/etc/nginx/lfswap-tag-key.conf#/t/tag-key.conf#" \
		-e "s#/var/log/nginx/access.log#/logs/access.log#" \
		-e "s#/var/log/lfswap/threat.log#/logs/threat.log#" \
		"$here/../lightningfork.conf"
}
render 8443 > site.conf
render 9443 > site-untrusted.conf

docker network create "$id" >/dev/null
docker run -d --name "$id-mock" --network "$id" --network-alias mock \
	--network-alias mempool.guide -v "$work:/t:ro" -v "$here/mock.py:/mock.py:ro" \
	"$PYTHON_IMAGE" python3 /mock.py /t >/dev/null
for n in nginx untrusted; do
	conf=site.conf
	[ "$n" = untrusted ] && conf=site-untrusted.conf
	alias=nginx
	[ "$n" = untrusted ] && alias=nginx-untrusted
	docker run -d --name "$id-$n" --network "$id" --network-alias "$alias" \
		-v "$work:/t:ro" -v "$work/$conf:/etc/nginx/conf.d/default.conf:ro" \
		-v "$work/nginx.conf:/etc/nginx/nginx.conf:ro" -v "$work/logs-$n:/logs" \
		"$NGINX_IMAGE" >/dev/null
done
sleep 2
for n in nginx untrusted; do
	if ! docker exec "$id-$n" nginx -t >/dev/null 2>&1; then
		docker exec "$id-$n" nginx -t || true
		docker logs "$id-$n" 2>&1 | tail -20
		exit 1
	fi
done

# The site loads when the explorer's name does not resolve (it is looked
# up per request): a slow or failing DNS must not stop nginx
sed "s#set \$lfswap_explorer mempool.guide:8443;#set \$lfswap_explorer explorer.invalid;#" \
	site.conf > site-nodns.conf
if ! docker run --rm --network "$id" -v "$work:/t:ro" \
	-v "$work/site-nodns.conf:/etc/nginx/conf.d/default.conf:ro" \
	-v "$work/nginx.conf:/etc/nginx/nginx.conf:ro" -v "$work/logs-nginx:/logs" \
	"$NGINX_IMAGE" nginx -t >/dev/null 2>&1; then
	echo "FAIL: the site does not load without the explorer's name" >&2
	exit 1
fi
echo "ok: the site loads without the explorer's name"

docker run --rm --network "$id" -v "$here/tests.py:/tests.py:ro" \
	-v "$work/logs-nginx:/logs:ro" "$PYTHON_IMAGE" python3 /tests.py

# Two clients in one IPv6 /64 share the limits of one client
v6=fd00:1f5:0:1
docker network create --ipv6 --subnet "$v6::/64" "$id-v6" >/dev/null
docker network connect --ip6 "$v6::2" "$id-v6" "$id-nginx"
for phase_ip in first:10 second:20; do
	docker run --rm --network "$id-v6" --ip6 "$v6::${phase_ip#*:}" \
		-e LFSWAP_NGINX="$v6::2" -e LFSWAP_PHASE="${phase_ip%%:*}" \
		-e LFSWAP_ONLY=SharedPrefix -v "$here/tests.py:/tests.py:ro" \
		"$PYTHON_IMAGE" python3 /tests.py
done
