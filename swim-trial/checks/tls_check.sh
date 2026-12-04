#!/bin/sh
# Check that the recorder verifies the server's certificate.
#
# A throwaway certificate authority and a TLS server are made on this computer. The
# recorder's own connect() is pointed at the server twice: with a certificate folder that
# holds the wrong authority (must be refused) and with the right one (must be trusted).
# Nothing is sent to the FAA. Takes about 40 seconds.
#
# Usage: tls_check.sh PYTHON
#   PYTHON has solace-pubsubplus installed, and PYTHONPATH reaches droneradar.
#   "swim.sh check-tls" runs it that way.
set -eu
python="$1"
here=$(cd "$(dirname "$0")" && pwd)
port="${SWIM_CHECK_PORT:-56443}"
work=$(mktemp -d)
server=""
finish() {
  exec 3>&- 2>/dev/null || true
  [ -z "$server" ] || kill "$server" 2>/dev/null || true
  rm -rf "$work"
}
trap finish EXIT
cd "$work"

make_root() {
  openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=$1" \
    -keyout "$2.key" -out "$2.pem" 2>/dev/null
}
make_root "Throwaway Test Root" ca
make_root "Unrelated Root" other
openssl req -newkey rsa:2048 -nodes -subj "/CN=localhost" \
  -keyout server.key -out server.csr 2>/dev/null
printf 'subjectAltName=DNS:localhost\nbasicConstraints=CA:FALSE\n' > ext.cnf
openssl x509 -req -in server.csr -CA ca.pem -CAkey ca.key -CAcreateserial -days 2 \
  -extfile ext.cnf -out server.pem 2>/dev/null
"$python" -m droneradar.swim --trust right trust --bundle ca.pem > /dev/null
"$python" -m droneradar.swim --trust wrong trust --bundle other.pem > /dev/null

# The server stops when its input ends, so its input is a pipe that this script holds open.
mkfifo hold
openssl s_server -accept "$port" -cert server.pem -key server.key < hold > server.log 2>&1 &
server=$!
exec 3> hold
sleep 1

"$python" "$here/tls_probe.py" wrong "$port" refuse
"$python" "$here/tls_probe.py" right "$port" pass
