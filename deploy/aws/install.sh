#!/bin/sh
# Set up or update the server. "aws.sh push" copies the repository to /opt/drone-radar/app
# and runs this as root. It is safe to run again: it never touches the recordings, the
# alerts or the connection file, and it does not start or stop either service.
set -eu
app=/opt/drone-radar/app
venv=/opt/drone-radar/venv
home=/var/lib/drone-radar
user=droneradar
python=python3.11

# Swap. The monitor uses about 1.1 GB and installing its libraries needs room too.
if [ ! -e /swapfile ]; then
  dd if=/dev/zero of=/swapfile bs=1M count=2048 status=none
  chmod 600 /swapfile
  mkswap /swapfile >/dev/null
  echo '/swapfile none swap sw 0 0' >>/etc/fstab
fi
swapon -a

dnf install -y -q "$python" "$python-pip" openssl rsync tar gzip

id "$user" >/dev/null 2>&1 || useradd --system --home-dir "$home" --shell /sbin/nologin "$user"
install -d -o "$user" -g "$user" -m 750 \
  "$home" "$home/swim" "$home/monitor" "$home/monitor/data" "$home/monitor/results"
chmod -R a+rX "$app"

# One Python environment for both services. The project is installed in place, so a later
# push only has to replace the files and restart.
[ -x "$venv/bin/python" ] || "$python" -m venv "$venv"
"$venv/bin/python" -m pip install --quiet --upgrade pip
"$venv/bin/python" -m pip install --quiet -e "$app" "solace-pubsubplus>=1.12,<2"

# The trained model the monitor loads, and the certificates the recorder checks the FAA's
# server against.
cp -R "$app/results/." "$home/monitor/results/"
chown -R "$user:$user" "$home/monitor/results"
# From a folder that user can read; the one this script starts in may not be.
cd "$home/swim"
runuser -u "$user" -- "$venv/bin/python" -m droneradar.swim --trust "$home/swim/trust" trust

# The recorder's connection details live in AWS Secrets Manager, never on this disk. These
# two helpers store the key that may read them, and read them into memory at each start.
rm -f "$home/swim/scds.env"
install -d -m 700 /etc/drone-radar
cat >/usr/local/sbin/drone-radar-install-key <<'EOF'
#!/bin/sh
# Reads "KEY_ID SECRET_KEY" on standard input and stores it where only root can read it.
set -eu
umask 077
mkdir -p /etc/drone-radar
read -r id key
[ -n "$id" ] && [ -n "$key" ] || { echo "no key arrived; nothing stored" >&2; exit 1; }
printf '[default]\naws_access_key_id=%s\naws_secret_access_key=%s\n' "$id" "$key" \
  >/etc/drone-radar/aws-credentials
echo "the key is stored on the server, readable only by root"
EOF
cat >/usr/local/sbin/drone-radar-fetch-secret <<'EOF'
#!/bin/sh
# Reads the FAA connection details from Secrets Manager. systemd runs this as root just
# before the recorder starts. The copy goes to /run, which is memory, not disk; only the
# recorder's user can read it and systemd removes it when the recorder stops. With --check
# it only says how many settings came back, never what they are.
set -eu
# Not from the recorder's folder: Python run from there as root would load code its user
# could have put there. -I does the same job for Python's own search path.
cd /
[ -f /etc/drone-radar/aws-credentials ] ||
  { echo "the server has no key yet: run 'aws.sh server-key'" >&2; exit 1; }
. /etc/drone-radar/server.conf
export SECRET_ID AWS_DEFAULT_REGION
export AWS_SHARED_CREDENTIALS_FILE=/etc/drone-radar/aws-credentials AWS_CONFIG_FILE=/dev/null
fetch() {
  /opt/drone-radar/venv/bin/python -I -c '
import os, sys
import boto3
from botocore.exceptions import BotoCoreError, ClientError
try:
    # Naming the profile keeps boto3 to that one file. Left to itself it would fall back
    # to the identity Lightsail gives every server, which can read nothing of ours.
    client = boto3.Session(profile_name="default").client("secretsmanager")
    value = client.get_secret_value(SecretId=os.environ["SECRET_ID"])["SecretString"]
except ClientError as error:
    sys.exit("could not read the secret: " + error.response["Error"]["Code"])
except BotoCoreError as error:
    sys.exit("could not read the secret: " + type(error).__name__)
sys.stdout.write(value)'
}
if [ "${1:-}" = --check ]; then
  found=$(fetch | grep -c "^SCDS_" || true)
  echo "settings the server can read from Secrets Manager: $found"
  [ "$found" -gt 0 ]
  exit
fi
umask 077
fetch >/run/drone-radar/scds.env.new
chown droneradar:droneradar /run/drone-radar/scds.env.new
mv /run/drone-radar/scds.env.new /run/drone-radar/scds.env
EOF
cat >/usr/local/sbin/drone-radar-alert-test <<'EOF'
#!/bin/sh
# Sends one test message through the same topic and key the alert service uses.
set -eu
cd /
[ -f /etc/drone-radar/alerts.conf ] ||
  { echo "no address has been set: run 'aws.sh alerts-to ADDRESS'" >&2; exit 1; }
. /etc/drone-radar/alerts.conf
export AWS_SHARED_CREDENTIALS_FILE=/etc/drone-radar/aws-credentials AWS_CONFIG_FILE=/dev/null
exec /opt/drone-radar/venv/bin/python -I -m droneradar.notify --topic "$ALERT_TOPIC" --test
EOF
chmod 700 /usr/local/sbin/drone-radar-install-key /usr/local/sbin/drone-radar-fetch-secret \
  /usr/local/sbin/drone-radar-alert-test

cat >/etc/systemd/system/swim-record.service <<EOF
[Unit]
Description=drone-radar: FAA terminal-track recorder
Wants=network-online.target
After=network-online.target
ConditionPathExists=/etc/drone-radar/aws-credentials

[Service]
User=$user
UMask=0077
WorkingDirectory=$home/swim
Environment=PYTHONUNBUFFERED=1
RuntimeDirectory=drone-radar
RuntimeDirectoryMode=0700
ExecStartPre=+/usr/local/sbin/drone-radar-fetch-secret
ExecStart=$venv/bin/python -m droneradar.swim --out tais --trust trust record --env /run/drone-radar/scds.env --hours 720
# The recorder exits 0 at its time or data limit and 3 if the FAA never answered: both are
# started again. It exits 2 on a refused sign-in or a missing setting, which must not be
# repeated, because a run of refused sign-ins could lock the account.
Restart=always
RestartSec=60
RestartPreventExitStatus=2
TimeoutStopSec=60
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=full

[Install]
WantedBy=multi-user.target
EOF

cat >/etc/systemd/system/radar-monitor.service <<EOF
[Unit]
Description=drone-radar: weather-radar monitor
Wants=network-online.target
After=network-online.target

[Service]
User=$user
UMask=0027
WorkingDirectory=$home/monitor
Environment=PYTHONUNBUFFERED=1 PYART_QUIET=1 MPLBACKEND=Agg HOME=$home
ExecStart=$venv/bin/drone-radar monitor
Restart=always
RestartSec=120
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=full

[Install]
WantedBy=multi-user.target
EOF

# Alerts by email. A third service reads what the monitor prints from the journal and
# passes each alert to an SNS topic, which emails it. It runs as a user of its own that
# owns nothing; systemd hands it a copy of the key. It does nothing until
# "aws.sh alerts-to" has named the topic.
cat >/etc/systemd/system/alert-notify.service <<EOF
[Unit]
Description=drone-radar: sends each of the monitor's alerts by email
Wants=network-online.target
After=network-online.target radar-monitor.service
ConditionPathExists=/etc/drone-radar/alerts.conf
ConditionPathExists=/etc/drone-radar/aws-credentials

[Service]
DynamicUser=yes
SupplementaryGroups=systemd-journal
StateDirectory=drone-radar-notify
WorkingDirectory=/
LoadCredential=aws:/etc/drone-radar/aws-credentials
EnvironmentFile=/etc/drone-radar/alerts.conf
Environment=PYTHONUNBUFFERED=1 AWS_SHARED_CREDENTIALS_FILE=%d/aws AWS_CONFIG_FILE=/dev/null
ExecStart=$venv/bin/python -I -m droneradar.notify --topic \${ALERT_TOPIC} --state /var/lib/drone-radar-notify
Restart=always
RestartSec=30
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes

[Install]
WantedBy=multi-user.target
EOF

# Nothing is started or set to start here: "aws.sh start" does both.
systemctl daemon-reload
echo "install: done. Python $("$venv/bin/python" -V | cut -d' ' -f2);" \
  "recorder $(systemctl is-active swim-record.service || true)," \
  "monitor $(systemctl is-active radar-monitor.service || true)"
