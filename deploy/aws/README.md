# Running the whole project on AWS

The laptop cannot stay on all the time. This moves everything that runs to
AWS, for the least money that works.

## What moves where

| Part of the project | On AWS |
| --- | --- |
| FAA recorder (`swim-trial/`) | The always-on server |
| Weather-radar monitor (`drone-radar monitor`) | The always-on server |
| The monitor's alerts | Emailed as each is raised, through an AWS notification topic |
| The FAA connection password | AWS Secrets Manager. Never on the server's disk |
| Radar analysis: model, back-tests, replay, the report's tests | A large machine that exists only while a run lasts |
| Derived analysis data (1.8 GB) | A private bucket |
| Raw radar files (56 GB) | Not stored. They are copies of a public archive; a run that needs them downloads them again, free |
| Results | Each run's `results/` is saved in the bucket, then copied to a checkout to commit |
| Code | GitHub, as now. `aws.sh` sends a checkout's files to AWS |

One thing does not move: editing the code and reviewing results still happen
on your own computer. It no longer has to stay on.

## Cost

Standing cost, every month:

| Item | A month |
| --- | --- |
| Server: Lightsail `small_3_0`, 2 GB memory, 60 GB disk, public address included | $12.00 |
| The password in Secrets Manager | $0.40 |
| Alert emails: the first 1,000 a month are free, then $2 for 100,000 | a few cents at most |
| Daily copies of the server's disk, kept a week | under $1 |
| Bucket holding 1.8 GB of derived data | about $0.05 |
| The server's fixed address, analysis network and role | $0 |
| **Total** | **about $13.50** |

Each analysis run, on top:

| Item | An hour |
| --- | --- |
| A machine with 8 processors, at the spare-capacity price (it varies; $0.15 to $0.20 on 2026-12-04) | about $0.20 |
| The same at the fixed price (`--on-demand`) | $0.40 |
| Its 120 GB disk and public address | $0.02 |

A full rebuild of the model from every logged flight took about three hours
on the laptop. Expect a few hours and **one to three dollars** on AWS. That
is an estimate: no full rebuild has been timed there yet.

The server's, the secret's and the email prices are from AWS's own price lists. The
analysis machine's are from a price lookup the same day. The snapshot and
bucket figures are small and from memory, not checked.

### Why these choices

- **Lightsail for the server.** Its flat price includes the disk and the
  public address. The same machine on EC2 is about $19 a month.
- **EC2 for analysis runs.** Lightsail's processors are throttled under
  sustained load and a stopped Lightsail server is still billed. An EC2
  machine can be told to delete itself when it switches off, so a run stops
  costing money the moment it ends, with nobody watching.
- **No ARM machines.** They are AWS's cheapest, but the radar library
  (Py-ART) publishes no Linux ARM build.
- **A machine with 8 processors.** The analysis never uses more than 8 at
  once. `aws.sh` asks for five such types in each of three zones, the zone
  AWS rates likeliest to have a spare machine first, and takes the first it
  is given.
- **Two regions.** The server is in `us-east-1`, beside the FAA's feed.
  Analysis machines run in `us-east-2`, because the account this was built
  for already had as many networks in `us-east-1` as AWS allows. Prices are
  the same and the public radar archive costs nothing to read from either.
  `DRONE_RADAR_ANALYSIS_REGION` changes it.
- **A key on the server, not a role.** A Lightsail server cannot be given an
  AWS role of its own, so it reads the password with a key that can do that
  one thing. An EC2 server could use a role and hold no key, for about $7 a
  month more.

## What you need

- The AWS command line, signed in (`aws login`).
- A checkout of this repository that has `swim-trial/` and `deploy/aws/`.
- For the recorder, a filled-in `data.nosync/swim-trial/scds.env` (see
  [swim-trial/README.md](../../swim-trial/README.md)).

## Moving over

### 1. The always-on server

```bash
deploy/aws/aws.sh check
```

Shows who is signed in, the server plan's price and everything that exists.

```bash
deploy/aws/aws.sh create
```

Makes an SSH key on this computer (`~/.ssh/drone-radar-lightsail`), gives AWS
its public half, starts the server, closes every port except SSH from the
network this computer is on, gives the server an address that does not
change, and switches on the daily copies. Billing starts here.

```bash
deploy/aws/aws.sh push
```

Copies the code and sets the server up: Python, the libraries, a user that
both services run as, and the two services. It starts nothing. Run it again
after any change to the code.

### 2. The FAA password

`scds.env` holds the FAA connection password, so run these two yourself.

```bash
deploy/aws/aws.sh secret
```

Puts the file's contents in AWS Secrets Manager, encrypted, straight from
the laptop. Run it again whenever the file changes.

```bash
deploy/aws/aws.sh server-key
```

Makes an AWS identity that can do one thing: read that secret, and only from
the server's own addresses. It makes a key for that identity and sends it
down the SSH connection to the server, without showing or saving it on the
laptop. It ends by counting the settings the server can read, which should
match the laptop's file. Running it again replaces the key.

What this does and does not protect:

- The password is never written to the server's disk, so it is in no disk
  copy either. Each time the recorder starts, the server reads the secret
  into memory (`/run/drone-radar`), where only the recorder's user can read
  it, and removes it when the recorder stops.
- The key is on the server's disk, readable only by root. Anyone who becomes
  root on the server can use it there to read the password.
- A copy of the key taken somewhere else opens nothing, because AWS accepts
  it only from the server's addresses.

### 3. Switching over

Stop the recorder and the monitor on the laptop. Only one recorder may read
the FAA queue at a time.

```bash
deploy/aws/aws.sh seed
```

Copies the laptop's recording and the monitor's alert log, so the server
carries on from them. It refuses while the laptop's recorder is running.

```bash
deploy/aws/aws.sh start
```

Starts both, and sets them to start again whenever the server restarts. The
monitor needs about two hours of radar history before it can raise an alert,
as it does on any fresh start.

### 4. Alerts by email

Without this the monitor's alerts stay in its log and `alerts.csv` on the
server until someone looks.

```bash
deploy/aws/aws.sh alerts-to you@example.com
```

Makes a notification topic, subscribes the address, lets the server's key
post to that one topic from the server's own addresses, and starts a third
service that passes each alert on. AWS emails the address a link: open it
and choose "Confirm subscription", because nothing is delivered until you
do. Run it again with another address to add one.

```bash
deploy/aws/aws.sh alerts-test
```

Sends one test message from the server, by the same route an alert takes.

Each email is the alert as the monitor prints it, with the local time and a
map link added. The subject gives the local time and the radar, and says
when the place is near a known NOPD launch site. An alert the monitor takes
back because rain followed is sent too, marked "Withdrawn".

### 5. The analysis

```bash
deploy/aws/aws.sh analysis-setup
```

Makes a private network, a private bucket and a role that lets an analysis
machine use that bucket and nothing else. Nothing here is billed while idle
except what the bucket stores.

```bash
deploy/aws/aws.sh analysis-seed
```

Copies the laptop's derived data (`data.nosync/`, without the raw radar
files and without the recorder's and the live monitor's folders) to the
bucket. About 1.8 GB.

After that the laptop's `data.nosync/radar` (56 GB) is no longer needed by
anything on AWS. Deleting it is your call; nothing here does it.

## Running an analysis

```bash
deploy/aws/aws.sh analyse 'drone-radar --data-dir data/full slow'
```

This sends the checkout's current code, starts a machine, and returns at
once with a run name. The machine installs the project, fetches the derived
data, runs the commands in order from the top of the checkout, saves
`results/` under the run's name and, if every command worked, the updated
derived data. Then it deletes itself. It also deletes itself after 12 hours
whatever happens.

Give several commands to run them one after another. A step that reads raw
radar files needs them downloaded first in the same run, as the main README
shows:

```bash
deploy/aws/aws.sh analyse \
  'drone-radar --data-dir data/full --volume-dir data flights --all-flights' \
  'drone-radar --data-dir data/full --volume-dir data radar --no-control-days' \
  'drone-radar --data-dir data/full --volume-dir data model'
```

| Command | What it does |
| --- | --- |
| `aws.sh analysis-status` | Machines running now and the latest runs |
| `aws.sh analysis-log RUN` | A run's log, during or after |
| `aws.sh analysis-pull RUN` | Copies the run's results to `data.nosync/aws/runs/RUN/results` |
| `aws.sh analysis-stop` | Deletes any analysis machine now |
| `aws.sh analyse --on-demand ...` | Uses the fixed price, which cannot be interrupted |

If AWS has no spare machine of any of the five types in any zone, nothing
is started and `aws.sh` says so. Try later, or use `--on-demand`. It never
pays the fixed price unasked.

Results reach git the same way as now: copy the pulled files into a
checkout's `results/`, review, commit.

## The server, afterwards

| Command | What it does |
| --- | --- |
| `aws.sh status` | Whether both are running, memory, disk, their last lines |
| `aws.sh logs recorder` or `monitor` | The recent log |
| `aws.sh pull` | Copies the recording and the alerts to `data.nosync/` |
| `aws.sh allow-me` | Opens SSH to the network you are on now |
| `aws.sh push` then `aws.sh stop` and `start` | Puts new code into use |
| `aws.sh secret` then `aws.sh stop recorder` and `start recorder` | Puts a changed password into use |
| `aws.sh server-key` | Replaces the server's key; the old one stops working, and the alert service restarts to use the new one |
| `aws.sh alerts-test` | Sends a test email from the server |
| `aws.sh stop alerts` or `start alerts` | Stops or restarts the emails; the monitor carries on either way |
| `aws.sh os-update` | Installs system updates and restarts the server |
| `aws.sh destroy` | Deletes the server, everything on it, and its key and identity |

After `aws.sh pull`, `swim-trial/swim.sh summary` and `match` work on the
laptop as before.

## Things to know

- **The server is reachable only by SSH, only from one network.** When you
  are somewhere else, `aws.sh allow-me` moves that opening to where you are.
  An analysis machine accepts no connections at all.
- **An analysis run at the spare-capacity price can be interrupted by AWS.**
  It happens: the first test run, on 2026-12-04, was taken back after 17
  minutes. `aws.sh analysis-status` then shows the run as interrupted, or as
  not finished with its machine gone. Whatever was in `results/` at that
  moment is saved as the run's `results-so-far`. The run has to be started
  again; the derived data is untouched, because only a run that worked
  updates it. Old copies of anything a run overwrites are kept for 30 days.
  For a long run that must not be lost, `--on-demand` costs about twice as
  much an hour and is never taken back.
- **A refused FAA sign-in stops the recorder for good**, until someone looks.
  It is not retried, because a run of refused sign-ins could lock the
  account. A feed that does not answer, or a secret that cannot be read, is
  retried every minute.
- **Expect many alert emails.** The monitor raised 91 alerts in 36 hours on
  3 and 4 December 2026, about 60 a day, most of them rated very low
  confidence. Every one is sent; nothing filters or groups them. A mail rule
  on the subject can.
- **An alert that cannot be sent waits** on the server and is tried again
  every 30 seconds, oldest first. `aws.sh status` shows how many are
  waiting. The sender starts from the moment it is first switched on:
  alerts raised before that are not sent.
- **The emails come from AWS**, as "drone-radar", and carry the alert's
  location in plain text.
- **System updates are not automatic.** Run `aws.sh os-update` now and then.
- A service that `aws.sh start` started comes back by itself when the server
  restarts. One that was stopped, or never started, stays stopped.

## What is on the server

| Path | What it is |
| --- | --- |
| `/opt/drone-radar/app` | The code, as `push` copied it |
| `/opt/drone-radar/venv` | The Python environment |
| `/var/lib/drone-radar/swim` | The recorder's folder: certificates, `tais/` |
| `/var/lib/drone-radar/monitor` | The monitor's folder: `data/`, `results/` |
| `/etc/drone-radar` | Root only: the key that reads the secret, and the secret's name |
| `/run/drone-radar` | In memory, only while the recorder runs: the connection details |
| `/var/lib/private/drone-radar-notify` | The alert sender's place in the monitor's log, and any alerts waiting to be sent |

## Removing everything

`aws.sh destroy` deletes the server, its fixed address, the alert topic, and
the identity and key that read the secret. `aws.sh analysis-teardown` removes the analysis
network and role. Two things are kept until you delete them yourself: the
bucket, and the secret in Secrets Manager, which goes on costing $0.40 a
month.
