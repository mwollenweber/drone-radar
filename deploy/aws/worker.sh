#!/bin/sh
# Runs once on a temporary analysis machine, started by "aws.sh analyse". Not for use by
# hand. The machine's start-up script has already unpacked the code into /srv/drone-radar
# and switches the machine off, which deletes it, when this script ends.
#
#   worker.sh BUCKET RUN
set -u
bucket=$1
run=$2
work=/srv/drone-radar
log=/var/log/drone-radar-run.log
there="s3://$bucket/runs/$run"
stage=setup

status() { echo "$1 $(date -u +%FT%TZ)" | aws s3 cp - "$there/status" --only-show-errors; }
send_log() { aws s3 cp "$log" "$there/log.txt" --only-show-errors; }

# Whatever ends this script, say how it ended and save the log before the machine goes.
finish() {
  code=$?
  [ "$stage" = done ] || [ -e "$taken" ] || status "failed during $stage, exit=$code"
  send_log
}
trap finish EXIT

# A machine bought at the spare-capacity price can be taken back by AWS, with two minutes'
# notice. Say so and save what there is, so the run is not left looking as if it were still
# going. On a machine at the fixed price the notice never comes.
taken=/run/drone-radar-taken-back
meta=http://169.254.169.254/latest
watch_for_notice() {
  while sleep 5; do
    token=$(curl -fsS -m 2 -X PUT -H "X-aws-ec2-metadata-token-ttl-seconds: 60" \
      "$meta/api/token") || continue
    curl -fsS -m 2 -o /dev/null -H "X-aws-ec2-metadata-token: $token" \
      "$meta/meta-data/spot/instance-action" 2>/dev/null || continue
    touch "$taken"
    echo "AWS is taking this machine back during: $stage"
    status "interrupted: AWS took the machine back during $stage; start the run again"
    send_log
    aws s3 sync "$work/results/" "$there/results-so-far/" --only-show-errors
    return
  done
}

status starting
# The log is copied out every two minutes, so it can be read while the run goes on.
(while sleep 120; do send_log; done) &
watch_for_notice &

set -e
dnf install -y -q python3.11 python3.11-pip
cd "$work"
python3.11 -m venv .venv
.venv/bin/python -m pip install --quiet --upgrade pip
.venv/bin/python -m pip install --quiet -e .
# The project's derived data. Raw radar files are not kept in the bucket: a step that
# needs them downloads them from the public archive, which costs nothing to read.
mkdir -p data
aws s3 sync "s3://$bucket/data/" data/ --only-show-errors
aws s3 cp "$there/commands.sh" /tmp/commands.sh --only-show-errors
set +e

stage=commands
status running
PATH="$work/.venv/bin:$PATH" PYART_QUIET=1 MPLBACKEND=Agg sh -eux /tmp/commands.sh
code=$?

stage=saving
aws s3 sync results/ "$there/results/" --only-show-errors
if [ "$code" -eq 0 ]; then
  # Only a run that worked updates the project's derived data.
  aws s3 sync data/ "s3://$bucket/data/" --only-show-errors \
    --exclude "radar/KHDC/*" --exclude "radar/TMSY/*" \
    --exclude "*/radar/KHDC/*" --exclude "*/radar/TMSY/*"
fi
stage=done
status "finished, commands exit=$code"
exit "$code"
