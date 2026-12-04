#!/bin/sh
# Run the whole project on AWS instead of a laptop. README.md beside this file explains it.
#
# The always-on server (the FAA recorder and the weather-radar monitor):
#   aws.sh check          show who is signed in, prices, and everything that exists
#   aws.sh create         make the SSH key and the server, and open SSH to this network only
#   aws.sh allow-me       open SSH to the network this computer is on now
#   aws.sh push           copy the code to the server and set it up (run again after changes)
#   aws.sh secret         put the FAA connection file, which holds the password, in
#                         AWS Secrets Manager
#   aws.sh server-key     give the server a key that can read that one secret, and
#                         nothing else, from the server's own address only
#   aws.sh fixed-address  give the server an address that never changes (create and
#                         server-key do this themselves)
#   aws.sh alerts-to ADDRESS  email each of the monitor's alerts to this address
#   aws.sh alerts-test    send a test message the same way
#   aws.sh seed           copy what the laptop has recorded so far
#   aws.sh start [name]   start the services, or "recorder", "monitor" or "alerts"; a started
#                         service also comes back when the server restarts
#   aws.sh stop [name]    stop them, and keep them stopped
#   aws.sh status         are they running, and what they last said
#   aws.sh logs name      the recorder's or the monitor's recent log
#   aws.sh pull           copy the recording and the alerts back to the laptop
#   aws.sh ssh            open a shell on the server
#   aws.sh os-update      install the operating system's updates and restart the server
#   aws.sh destroy        delete the server and its key on AWS
#
# The radar analysis, on a large machine that exists only while a run lasts:
#   aws.sh analysis-setup            make its network, bucket and role (free while idle)
#   aws.sh analysis-seed             copy the laptop's derived analysis data to the bucket
#   aws.sh analyse [--on-demand] 'command' ['command' ...]
#                                    start a machine, run the commands, save, delete it
#   aws.sh analysis-status           machines running now, and recent runs
#   aws.sh analysis-log RUN [lines]  a run's log, during or after
#   aws.sh analysis-pull RUN         copy a run's results to the laptop
#   aws.sh analysis-stop             delete any analysis machine now
#   aws.sh analysis-teardown         remove the network and role; the bucket is kept
#
# Settings, all optional: DRONE_RADAR_INSTANCE (server name, default drone-radar),
# AWS_REGION (default us-east-1, where the FAA's server and the radar archive are),
# DRONE_RADAR_BUNDLE (server plan, default small_3_0), DRONE_RADAR_WORK (the laptop's data
# folder), DRONE_RADAR_REPO (the checkout whose code is sent, default the one this file is
# in), DRONE_RADAR_ANALYSIS_REGION (default us-east-2), DRONE_RADAR_ANALYSIS_TYPES (machine
# types to try in order), DRONE_RADAR_MAX_HOURS (an analysis machine deletes itself after
# this long whatever happens, default 12).
set -eu
here=$(cd "$(dirname "$0")" && pwd)
repo=${DRONE_RADAR_REPO:-$(cd "$here/../.." && pwd)}
name=${DRONE_RADAR_INSTANCE:-drone-radar}
region=${AWS_REGION:-${AWS_DEFAULT_REGION:-us-east-1}}
zone=${DRONE_RADAR_ZONE:-${region}a}
bundle=${DRONE_RADAR_BUNDLE:-small_3_0}
blueprint=amazon_linux_2023
work=${DRONE_RADAR_WORK:-$repo/data.nosync}
key=${DRONE_RADAR_KEY:-$HOME/.ssh/drone-radar-lightsail}
known=$HOME/.ssh/drone-radar-known_hosts
login=ec2-user
home=/var/lib/drone-radar
host=
stack=drone-radar-analysis
# Analysis machines run in a second region because the account this was built for has no
# room for another network in the first. The public radar archive costs nothing to read
# from either.
aregion=${DRONE_RADAR_ANALYSIS_REGION:-us-east-2}
# Eight processors each; the first three have 32 GB of memory, the others 16 GB.
kinds=${DRONE_RADAR_ANALYSIS_TYPES:-"m7i.2xlarge m6i.2xlarge m7a.2xlarge c7i.2xlarge c6i.2xlarge"}
secret=${DRONE_RADAR_SECRET:-drone-radar/scds-env}
hours=${DRONE_RADAR_MAX_HOURS:-12}
disk=${DRONE_RADAR_ANALYSIS_DISK_GB:-120}

lightsail() { aws lightsail --region "$region" --output text "$@"; }

address() {
  [ -n "$host" ] || host=$(lightsail get-instance --instance-name "$name" \
    --query instance.publicIpAddress)
  echo "$host"
}

options() {
  echo "-i $key -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new" \
    "-o UserKnownHostsFile=$known -o ConnectTimeout=15"
}

# Run a command on the server. With no command, the script on standard input runs as root.
remote() {
  address >/dev/null
  if [ $# -eq 0 ]; then
    # shellcheck disable=SC2046
    ssh $(options) "$login@$host" 'sudo sh -s'
  else
    # shellcheck disable=SC2046
    ssh $(options) "$login@$host" "$@"
  fi
}

# The repository's files as they are in the working tree, committed or not, as a tar.gz on
# standard output. Nothing git ignores is included.
pack() {
  if [ ! -f "$repo/deploy/aws/install.sh" ] || [ ! -f "$repo/src/droneradar/swim.py" ]; then
    echo "aws.sh: $repo is not a checkout with the recorder and deploy/aws in it;" \
      "set DRONE_RADAR_REPO to one" >&2
    return 2
  fi
  (cd "$repo" && git ls-files -z --cached --others --exclude-standard -- \
    src pyproject.toml results deploy/aws swim-trial |
    COPYFILE_DISABLE=1 tar --no-xattrs --null -T - -czf -)
}

# One value the analysis-setup step reported, by name.
output() {
  aws cloudformation describe-stacks --region "$aregion" --stack-name "$stack" --output text \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue"
}

# Analysis machines that exist now.
machines() {
  aws ec2 describe-instances --region "$aregion" --output text \
    --filters Name=tag:project,Values=drone-radar \
    Name=instance-state-name,Values=pending,running,stopping,shutting-down --query "$1"
}

# The zones an analysis machine could go in, one "score subnet zone" a line, the zone AWS
# rates likeliest to have a spare machine first.
zones() {
  # shellcheck disable=SC2086
  scores=$(aws ec2 get-spot-placement-scores --region "$aregion" --output text \
    --instance-types $kinds --target-capacity 1 --single-availability-zone \
    --region-names "$aregion" --query 'SpotPlacementScores[].[AvailabilityZoneId,Score]' \
    2>/dev/null || true)
  # shellcheck disable=SC2046
  aws ec2 describe-subnets --region "$aregion" --output text \
    --subnet-ids $(output Subnets | tr ',' ' ') \
    --query 'Subnets[].[SubnetId,AvailabilityZone,AvailabilityZoneId]' |
    while read -r subnet zone id; do
      score=$(echo "$scores" | awk -v id="$id" '$1 == id {print $2}')
      echo "${score:-0} $subnet $zone"
    done | sort -rn
}

units() {
  case "${1:-all}" in
    recorder) echo swim-record.service ;;
    monitor) echo radar-monitor.service ;;
    alerts) echo alert-notify.service ;;
    all) echo swim-record.service radar-monitor.service alert-notify.service ;;
    *) echo "aws.sh: say recorder, monitor or alerts" >&2; exit 2 ;;
  esac
}

wait_for_ssh() {
  tries=0
  until remote true </dev/null 2>/dev/null; do
    tries=$((tries + 1))
    [ "$tries" -lt 30 ] || { echo "aws.sh: the server does not answer SSH" >&2; exit 1; }
    sleep 5
  done
}

# An address that stays the same when the server is stopped and started, and that the
# server's key can be limited to. Lightsail does not charge for one while it is attached
# to a server.
fixed_address() {
  lightsail get-static-ip --static-ip-name "$name-ip" >/dev/null 2>&1 ||
    lightsail allocate-static-ip --static-ip-name "$name-ip" >/dev/null
  if [ "$(lightsail get-static-ip --static-ip-name "$name-ip" \
    --query staticIp.attachedTo)" != "$name" ]; then
    lightsail attach-static-ip --static-ip-name "$name-ip" --instance-name "$name" >/dev/null
    echo "aws.sh: the server's address is now fixed; waiting for it to answer there"
    sleep 10
  fi
  host=$(lightsail get-static-ip --static-ip-name "$name-ip" --query staticIp.ipAddress)
  wait_for_ssh
}

# The server's own addresses, as a list for a permission's condition. A key limited to
# them opens nothing from anywhere else, in a copy of the disk for instance.
addresses() {
  from="\"$host/32\""
  six=$(lightsail get-instance --instance-name "$name" --query 'instance.ipv6Addresses[0]')
  case "$six" in None | "") ;; *) from="$from, \"$six/128\"" ;; esac
}

# Write the permission "the server's key may do ACTION on RESOURCE, from the server only".
permission() {
  cat >"$scratch/policy.json" <<POLICY
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "$1",
      "Resource": "$2",
      "Condition": {"IpAddress": {"aws:SourceIp": [$from]}}
    }
  ]
}
POLICY
}

allow_me() {
  mine=$(curl -fsS --max-time 10 https://checkip.amazonaws.com)
  lightsail put-instance-public-ports --instance-name "$name" \
    --port-infos "fromPort=22,toPort=22,protocol=tcp,cidrs=$mine/32" >/dev/null
  echo "aws.sh: SSH is open to $mine only; every other port is closed"
}

case "${1:-}" in
  check)
    echo "signed in as: $(aws sts get-caller-identity --query Arn --output text |
      sed -E 's/[0-9]{12}/<account>/')"
    echo "region: $region"
    echo "server plan $bundle (US dollars a month, GB memory, processors, GB disk, GB transfer):"
    lightsail get-bundles --query \
      "bundles[?bundleId=='$bundle'].[price,ramSizeInGb,cpuCount,diskSizeInGb,transferPerMonthInGb]"
    echo "servers in this region:"
    lightsail get-instances --query "instances[].[name,state.name,bundleId,createdAt]"
    echo "analysis machines running now (each costs money by the hour):"
    machines "Reservations[].Instances[].[InstanceId,InstanceType,State.Name,LaunchTime]"
    echo "analysis network, bucket and role ($aregion): $(aws cloudformation describe-stacks \
      --region "$aregion" --stack-name "$stack" --output text \
      --query 'Stacks[0].StackStatus' 2>/dev/null || echo "not set up")"
    ;;
  create)
    if [ ! -f "$key" ]; then
      mkdir -p "$(dirname "$key")"
      ssh-keygen -q -t rsa -b 4096 -N "" -C "$name" -f "$key"
      echo "aws.sh: made the SSH key $key; it stays on this computer"
    fi
    # Lightsail will not let a key and a server share a name.
    lightsail get-key-pair --key-pair-name "$name-key" >/dev/null 2>&1 ||
      lightsail import-key-pair --key-pair-name "$name-key" \
        --public-key-base64 "file://$key.pub" >/dev/null
    lightsail create-instances --instance-names "$name" --availability-zone "$zone" \
      --blueprint-id "$blueprint" --bundle-id "$bundle" --key-pair-name "$name-key" \
      --tags key=project,value=drone-radar >/dev/null
    echo "aws.sh: waiting for the server to start"
    until [ "$(lightsail get-instance-state --instance-name "$name" --query state.name)" = running ]
    do sleep 5; done
    allow_me
    # A copy of the server's disk every day, kept for a week, in case the server is lost.
    lightsail enable-add-on --resource-name "$name" --add-on-request \
      "addOnType=AutoSnapshot,autoSnapshotAddOnRequest={snapshotTimeOfDay=09:00}" \
      >/dev/null || echo "aws.sh: could not switch on daily snapshots; the server has no backup"
    fixed_address
    echo "aws.sh: $name is up at $(address). Next: aws.sh push"
    ;;
  allow-me)
    allow_me
    ;;
  fixed-address)
    fixed_address
    echo "aws.sh: $name is at $host, and stays there"
    ;;
  push)
    scratch=$(mktemp -d)
    trap 'rm -rf "$scratch"' EXIT
    pack >"$scratch/app.tgz"
    remote 'cat >/tmp/drone-radar-app.tgz' <"$scratch/app.tgz"
    remote <<REMOTE
umask 077
mkdir -p /etc/drone-radar
printf 'SECRET_ID=%s\nAWS_DEFAULT_REGION=%s\n' '$secret' '$region' >/etc/drone-radar/server.conf
REMOTE
    remote <<'REMOTE'
set -eu
mkdir -p /opt/drone-radar
rm -rf /opt/drone-radar/app.new
mkdir /opt/drone-radar/app.new
tar -xzf /tmp/drone-radar-app.tgz -C /opt/drone-radar/app.new
rm -f /tmp/drone-radar-app.tgz
rm -rf /opt/drone-radar/app.old
[ ! -d /opt/drone-radar/app ] || mv /opt/drone-radar/app /opt/drone-radar/app.old
mv /opt/drone-radar/app.new /opt/drone-radar/app
sh /opt/drone-radar/app/deploy/aws/install.sh
REMOTE
    echo "aws.sh: code is on the server. Running services keep the old code until restarted."
    ;;
  secret)
    file=$work/swim-trial/scds.env
    [ -f "$file" ] || { echo "aws.sh: no $file" >&2; exit 2; }
    # Straight from the laptop's file to Secrets Manager. The server never stores it: the
    # recorder reads it into memory each time it starts.
    if aws secretsmanager describe-secret --region "$region" --secret-id "$secret" \
      >/dev/null 2>&1; then
      aws secretsmanager put-secret-value --region "$region" --secret-id "$secret" \
        --secret-string "file://$file" >/dev/null
    else
      aws secretsmanager create-secret --region "$region" --name "$secret" \
        --description "FAA SCDS connection details for the drone-radar recorder" \
        --tags Key=project,Value=drone-radar --secret-string "file://$file" >/dev/null
    fi
    echo "aws.sh: the connection details are in Secrets Manager as $secret"
    ;;
  server-key)
    who=$name-server
    arn=$(aws secretsmanager describe-secret --region "$region" --secret-id "$secret" \
      --query ARN --output text 2>/dev/null) ||
      { echo "aws.sh: no secret named $secret yet; run 'aws.sh secret' first" >&2; exit 2; }
    scratch=$(mktemp -d)
    trap 'rm -rf "$scratch"' EXIT
    fixed_address
    addresses
    permission secretsmanager:GetSecretValue "$arn"
    aws iam get-user --user-name "$who" >/dev/null 2>&1 ||
      aws iam create-user --user-name "$who" --tags Key=project,Value=drone-radar >/dev/null
    aws iam put-user-policy --user-name "$who" --policy-name read-faa-connection \
      --policy-document "file://$scratch/policy.json"
    # Any earlier key stops working before the new one is made.
    for id in $(aws iam list-access-keys --user-name "$who" --output text \
      --query 'AccessKeyMetadata[].AccessKeyId'); do
      aws iam delete-access-key --user-name "$who" --access-key-id "$id"
    done
    # The new key goes straight down the SSH connection. It is never shown or saved here.
    aws iam create-access-key --user-name "$who" --output text \
      --query 'AccessKey.[AccessKeyId,SecretAccessKey]' |
      remote sudo /usr/local/sbin/drone-radar-install-key
    echo "aws.sh: that key can read $secret and nothing else, and only from the server"
    echo "aws.sh: checking that the server can read it; a new key takes a few seconds to work"
    tries=0
    until remote sudo /usr/local/sbin/drone-radar-fetch-secret --check </dev/null >/dev/null 2>&1; do
      tries=$((tries + 1))
      if [ "$tries" -ge 8 ]; then
        remote sudo /usr/local/sbin/drone-radar-fetch-secret --check </dev/null || true
        echo "aws.sh: the server cannot read the secret; nothing was started" >&2
        exit 1
      fi
      sleep 10
    done
    remote sudo /usr/local/sbin/drone-radar-fetch-secret --check </dev/null
    echo "aws.sh: this computer's file has" \
      "$(grep -c '^SCDS_' "$work/swim-trial/scds.env" 2>/dev/null || true) settings;" \
      "the two numbers should match"
    # The alert service was handed a copy of the old key when it started, and that key is
    # gone now. Restart it, if it is running, so it picks up the new one.
    remote sudo systemctl try-restart alert-notify.service </dev/null
    ;;
  alerts-to)
    who=$name-server
    aws iam get-user --user-name "$who" >/dev/null 2>&1 ||
      { echo "aws.sh: the server has no key yet; run 'aws.sh server-key' first" >&2; exit 2; }
    scratch=$(mktemp -d)
    trap 'rm -rf "$scratch"' EXIT
    # A topic is a mailing list of AWS's: the server posts an alert to it, and AWS emails
    # everyone subscribed.
    topic=$(aws sns create-topic --region "$region" --name "$name-alerts" \
      --attributes DisplayName=drone-radar --tags Key=project,Value=drone-radar \
      --query TopicArn --output text)
    fixed_address
    addresses
    permission sns:Publish "$topic"
    aws iam put-user-policy --user-name "$who" --policy-name send-alerts \
      --policy-document "file://$scratch/policy.json"
    remote <<REMOTE
umask 077
mkdir -p /etc/drone-radar
printf 'ALERT_TOPIC=%s\n' '$topic' >/etc/drone-radar/alerts.conf
systemctl --quiet enable alert-notify.service
systemctl restart alert-notify.service
REMOTE
    if [ -z "${2:-}" ]; then
      echo "aws.sh: the server now posts each alert to the topic $name-alerts, but nobody is"
      echo "subscribed to it. To receive them: aws.sh alerts-to you@example.com"
      exit 0
    fi
    aws sns subscribe --region "$region" --topic-arn "$topic" --protocol email \
      --notification-endpoint "$2" >/dev/null
    echo "aws.sh: AWS has emailed $2 a link. Open it and choose 'Confirm subscription':"
    echo "nothing is delivered until you do. Then check it with: aws.sh alerts-test"
    ;;
  alerts-test)
    remote sudo /usr/local/sbin/drone-radar-alert-test </dev/null
    ;;
  seed)
    if remote "sudo test -e $home/swim/tais/coverage.jsonl" </dev/null &&
      [ "${2:-}" != --force ]; then
      echo "aws.sh: the server already has a recording; 'seed --force' would overwrite it" >&2
      exit 2
    fi
    if pgrep -f "droneradar.swim .*record" >/dev/null; then
      echo "aws.sh: the recorder is still running on this computer; stop it first (Ctrl-C)" >&2
      exit 2
    fi
    COPYFILE_DISABLE=1 tar --no-xattrs -C "$work/swim-trial" -czf - tais |
      remote "sudo -u droneradar tar -xzf - -C $home/swim"
    echo "aws.sh: the recording so far is on the server"
    if [ -f "$work/monitor/alerts.csv" ]; then
      remote "sudo -u droneradar mkdir -p $home/monitor/data/monitor" </dev/null
      # The alert log, and the two downloads the monitor keeps beside it, so that its first
      # start on the server does not depend on fetching them again.
      (cd "$work/monitor" &&
        for f in alerts.csv flight_log.csv police_districts.geojson; do
          [ ! -f "$f" ] || echo "$f"
        done | COPYFILE_DISABLE=1 tar --no-xattrs -czf - -T -) |
        remote "sudo -u droneradar tar -xzf - -C $home/monitor/data/monitor"
      echo "aws.sh: so is the monitor's alert log"
    fi
    ;;
  start | stop)
    list=$(units "${2:-all}")
    # A started service also starts when the server restarts; a stopped one stays stopped.
    if [ "$1" = start ]; then verb=enable; else verb=disable; fi
    # shellcheck disable=SC2086
    remote sudo systemctl --quiet "$verb" --now $list </dev/null
    sleep 3
    # shellcheck disable=SC2086
    remote systemctl is-active $list </dev/null || true
    ;;
  status)
    remote <<REMOTE
echo "recorder: \$(systemctl is-active swim-record.service); monitor: \$(systemctl is-active radar-monitor.service); alerts by email: \$(systemctl is-active alert-notify.service)"
uptime
free -m | awk 'NR==2 {print "memory: " \$3 " MB used of " \$2} NR==3 {print "swap: " \$3 " MB used"}'
df -h / | awk 'NR==2 {print "disk: " \$3 " used of " \$2}'
echo "--- recorder"
tail -n 3 $home/swim/tais/record.log 2>/dev/null || echo "no recording yet"
echo "--- monitor"
journalctl -u radar-monitor.service -n 5 --no-pager -o cat
echo "--- alerts by email"
journalctl -u alert-notify.service -n 3 --no-pager -o cat
echo "waiting to be sent: \$(ls /var/lib/private/drone-radar-notify/outbox 2>/dev/null | wc -l)"
REMOTE
    ;;
  logs)
    [ -n "${2:-}" ] && [ "$2" != all ] ||
      { echo "aws.sh: say which log: recorder, monitor or alerts" >&2; exit 2; }
    list=$(units "$2")
    remote sudo journalctl -u "$list" -n "${3:-60}" --no-pager -o short-iso </dev/null
    ;;
  pull)
    address >/dev/null
    mkdir -p "$work/swim-trial/tais" "$work/monitor"
    rsync -az -e "ssh $(options)" --rsync-path="sudo rsync" \
      "$login@$host:$home/swim/tais/" "$work/swim-trial/tais/"
    rsync -az -e "ssh $(options)" --rsync-path="sudo rsync" \
      "$login@$host:$home/monitor/data/monitor/alerts.csv" "$work/monitor/alerts.csv"
    echo "aws.sh: the recording is in $work/swim-trial/tais, the alerts in $work/monitor"
    ;;
  ssh)
    address >/dev/null
    # shellcheck disable=SC2046
    exec ssh $(options) "$login@$host"
    ;;
  os-update)
    remote <<'REMOTE'
dnf upgrade -y -q --releasever=latest
systemctl reboot
REMOTE
    ;;
  destroy)
    echo "This deletes the server $name, with every recording and alert on it."
    printf "Type the server's name to go on: "
    read -r answer
    [ "$answer" = "$name" ] || { echo "aws.sh: nothing deleted"; exit 1; }
    # The fixed address first: one that is left over, attached to nothing, is billed.
    if lightsail get-static-ip --static-ip-name "$name-ip" >/dev/null 2>&1; then
      lightsail detach-static-ip --static-ip-name "$name-ip" >/dev/null 2>&1 || true
      sleep 5
      lightsail release-static-ip --static-ip-name "$name-ip" >/dev/null ||
        echo "aws.sh: could not release the address $name-ip; release it in the console" >&2
    fi
    lightsail delete-instance --instance-name "$name" --force-delete-add-ons >/dev/null
    lightsail delete-key-pair --key-pair-name "$name-key" >/dev/null
    for id in $(aws iam list-access-keys --user-name "$name-server" --output text \
      --query 'AccessKeyMetadata[].AccessKeyId' 2>/dev/null); do
      aws iam delete-access-key --user-name "$name-server" --access-key-id "$id"
    done
    aws iam delete-user-policy --user-name "$name-server" --policy-name read-faa-connection \
      2>/dev/null || true
    aws iam delete-user-policy --user-name "$name-server" --policy-name send-alerts \
      2>/dev/null || true
    for topic in $(aws sns list-topics --region "$region" --output text \
      --query "Topics[?ends_with(TopicArn, ':$name-alerts')].TopicArn" 2>/dev/null); do
      aws sns delete-topic --region "$region" --topic-arn "$topic"
    done
    aws iam delete-user --user-name "$name-server" 2>/dev/null || true
    rm -f "$known"
    echo "aws.sh: deleted. The key $key is still on this computer; delete it if you like."
    echo "The secret $secret is still in Secrets Manager; delete it there when done."
    ;;
  analysis-setup)
    aws cloudformation deploy --region "$aregion" --stack-name "$stack" \
      --template-file "$here/analysis.yaml" --capabilities CAPABILITY_IAM \
      --tags project=drone-radar --no-fail-on-empty-changeset
    echo "aws.sh: ready. Bucket: $(output Bucket)"
    ;;
  analysis-seed)
    # Everything the analysis has derived. Not the raw radar files, which are public and
    # downloaded again when needed, and not the recorder's or the live monitor's folders.
    aws s3 sync "$work/" "s3://$(output Bucket)/data/" --region "$aregion" --only-show-errors \
      --exclude ".DS_Store" --exclude "*/.DS_Store" \
      --exclude "radar/KHDC/*" --exclude "radar/TMSY/*" \
      --exclude "*/radar/KHDC/*" --exclude "*/radar/TMSY/*" \
      --exclude "swim-trial/*" --exclude "aws/*" --exclude "monitor/*"
    echo "aws.sh: the derived data is in the bucket"
    ;;
  analyse)
    shift
    market=spot
    if [ "${1:-}" = --on-demand ]; then
      market=on-demand
      shift
    fi
    if [ $# -eq 0 ]; then
      echo "aws.sh: give the commands, for example:" \
        "aws.sh analyse 'drone-radar --data-dir data/full slow'" >&2
      exit 2
    fi
    bucket=$(output Bucket)
    run=$(date -u +%Y%m%dT%H%M%SZ)
    there="s3://$bucket/runs/$run"
    scratch=$(mktemp -d)
    # Until a machine has started, a failure leaves nothing behind: no run in the bucket.
    started=
    trap 'rm -rf "$scratch"; [ -n "$started" ] ||
      aws s3 rm "$there/" --recursive --region "$aregion" --only-show-errors || true' EXIT
    printf '%s\n' "$@" >"$scratch/commands.sh"
    pack >"$scratch/app.tgz"
    aws s3 cp "$scratch/commands.sh" "$there/commands.sh" --region "$aregion" --only-show-errors
    aws s3 cp "$scratch/app.tgz" "$there/app.tgz" --region "$aregion" --only-show-errors
    # The machine's start-up script. Switching itself off deletes the machine, and the first
    # command makes sure that happens even if everything after it hangs.
    cat >"$scratch/boot.sh" <<BOOT
#!/bin/bash
shutdown -h +$((hours * 60))
exec >/var/log/drone-radar-run.log 2>&1
mkdir -p /srv/drone-radar
aws s3 cp "$there/app.tgz" /tmp/app.tgz --only-show-errors
tar -xzf /tmp/app.tgz -C /srv/drone-radar
sh /srv/drone-radar/deploy/aws/worker.sh "$bucket" "$run"
shutdown -h now
BOOT
    image=resolve:ssm:/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64
    tags="{Key=Name,Value=drone-radar-analysis},{Key=project,Value=drone-radar}"
    set -- --region "$aregion" --output text --query 'Instances[0].InstanceId' \
      --image-id "$image" \
      --security-group-ids "$(output Firewall)" \
      --iam-instance-profile "Name=$(output Profile)" \
      --instance-initiated-shutdown-behavior terminate \
      --metadata-options HttpTokens=required \
      --block-device-mappings \
      "DeviceName=/dev/xvda,Ebs={VolumeSize=$disk,VolumeType=gp3,DeleteOnTermination=true}" \
      --tag-specifications "ResourceType=instance,Tags=[$tags,{Key=run,Value=$run}]" \
      --user-data "file://$scratch/boot.sh"
    if [ "$market" = spot ]; then
      set -- "$@" --instance-market-options \
        "MarketType=spot,SpotOptions={SpotInstanceType=one-time,InstanceInterruptionBehavior=terminate}"
    fi
    zones >"$scratch/zones"
    machine=
    # Every zone, likeliest first, and every type in each, until AWS has one to give.
    while read -r score subnet zone <&3; do
      for kind in $kinds; do
        machine=$(aws ec2 run-instances "$@" --subnet-id "$subnet" --instance-type "$kind" \
          2>"$scratch/refused") && break 2
        machine=
        if ! grep -Eq "InsufficientInstanceCapacity|SpotMaxPriceTooLow|Unsupported" \
          "$scratch/refused"; then
          cat "$scratch/refused" >&2
          exit 1
        fi
      done
      echo "aws.sh: AWS has no $market machine in $zone right now"
    done 3<"$scratch/zones"
    if [ -z "$machine" ]; then
      echo "aws.sh: no $market machine of any type, so nothing was started. Try again later." >&2
      [ "$market" = on-demand ] || echo "Or pay the fixed price, about twice as much:" \
        "aws.sh analyse --on-demand ..." >&2
      exit 1
    fi
    started=yes
    echo "aws.sh: run $run started on $machine ($kind in $zone, $market)."
    echo "It deletes itself when the commands end, and after $hours hours whatever happens."
    echo "Follow it with: aws.sh analysis-log $run"
    ;;
  analysis-status)
    echo "machines running now:"
    machines \
      "Reservations[].Instances[].[InstanceId,InstanceType,State.Name,LaunchTime,Tags[?Key=='run']|[0].Value]"
    bucket=$(output Bucket)
    echo "latest runs:"
    live=$(machines "Reservations[].Instances[].Tags[?Key=='run']|[].Value" | tr '\t\n' '  ')
    aws s3 ls "s3://$bucket/runs/" --region "$aregion" | awk '{print $2}' | tr -d / | tail -n 8 |
      while read -r run; do
        state=$(aws s3 cp "s3://$bucket/runs/$run/status" - --region "$aregion" \
          2>/dev/null || echo "no status yet")
        # A run that still says it is going, with no machine left, did not finish: AWS took
        # the machine back, or it was stopped.
        case "$state" in
          starting* | running* | "no status yet")
            case " $live " in
              *" $run "*) ;;
              *) state="did not finish: its machine is gone (last heard: $state)" ;;
            esac
            ;;
        esac
        echo "  $run: $state"
      done
    ;;
  analysis-log)
    [ -n "${2:-}" ] || { echo "aws.sh: say which run" >&2; exit 2; }
    aws s3 cp "s3://$(output Bucket)/runs/$2/log.txt" - --region "$aregion" | tail -n "${3:-60}"
    ;;
  analysis-pull)
    [ -n "${2:-}" ] || { echo "aws.sh: say which run" >&2; exit 2; }
    mkdir -p "$work/aws/runs/$2/results"
    aws s3 sync "s3://$(output Bucket)/runs/$2/results/" "$work/aws/runs/$2/results/" \
      --region "$aregion" --only-show-errors
    echo "aws.sh: the run's results are in $work/aws/runs/$2/results"
    ;;
  analysis-stop)
    found=$(machines "Reservations[].Instances[].InstanceId")
    if [ -z "$found" ]; then
      echo "aws.sh: no analysis machine is running"
    else
      # shellcheck disable=SC2086
      aws ec2 terminate-instances --region "$aregion" --instance-ids $found >/dev/null
      echo "aws.sh: deleting $found"
    fi
    ;;
  analysis-teardown)
    bucket=$(output Bucket)
    aws cloudformation delete-stack --region "$aregion" --stack-name "$stack"
    echo "aws.sh: removing the network and role. The bucket $bucket and its data are kept;"
    echo "delete it in the S3 console when you no longer want the data."
    ;;
  *)
    sed -n '2,45p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
    ;;
esac
