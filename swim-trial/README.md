# FAA terminal-track trial

**Status: connects to the live feed and records from it (first run
2026-12-04). The feed does carry tracks with no transponder for New Orleans.
Whether any of them is a drone is not yet known.**

## The question

The public weather radars do not show NOPD's drones (see
[REPORT.md](../REPORT.md)). One other radar covers the city at drone heights:
the FAA's airport surveillance radar at Louis Armstrong airport. The FAA
publishes what each approach-control radar system is tracking, live and free,
through its SWIM Cloud Distribution Service (SCDS): the TAIS service of the
STDDS product.

An NOPD drone carries no transponder that this radar reads. It could be in
the feed only as a track with no beacon code. The trial asks two things:

1. Does the feed carry tracks with no transponder for New Orleans approach
   control (`MSY`) at all? **Yes** (see [the first run](#what-the-first-run-showed)).
2. Are any of them the drones? Not known. Airport radars of this kind are
   designed to suppress small, slow targets such as birds, and the logged
   flights are 6 to 32 km from it.

The trial records the feed for a day or two and compares it with the logged
flights. The odds are not good, but it is free and takes little effort.

## What you need

- A free SCDS account with a TAIS subscription (next section).
- Python 3.11 or later and the `openssl` program.
- A computer that stays on while it records. `swim.sh` stops a Mac from
  idle-sleeping; closing the lid still puts it to sleep.

## 1. Get a subscription

Steps 1 to 4 follow the FAA's 2019 SCDS user guide. The portal may have
changed since. Step 5 is what the FAA sent in December 2026.

1. Create an account at <https://portal.swim.faa.gov/home> and confirm it by
   email.
2. On the Subscriptions page, create a subscription. Choose product
   **STDDS**, then service **TAIS** (the approval email calls it "Terminal
   Automation Information").
3. At the filter step, choose the facility **MSY**. The approval email shows
   the result as `Source Tracon: MSY` and `Message Type: ALL`. Without the
   filter the queue receives every facility in the country, by one estimate
   about 260 GB a day. The recorder throws the rest away and stops by itself
   at 50 GB (`--max-gb`), but a filtered subscription is far lighter. A
   subscription cannot be edited afterwards, only removed and requested
   again.
4. Give it a name and a reason, and accept the terms. Read them: they are
   your agreement with the FAA, and this trial was written without a checked
   copy of them. Read them again before passing a recording to anyone.
5. When the subscription is approved, the FAA emails its connection details.
   The email leaves out the Connection Password and links to the
   subscription's page on the portal, which shows it.

## 2. Set up

From the top of the repository:

```bash
swim-trial/swim.sh setup
```

This makes the working folder `data.nosync/swim-trial/`, which is out of git
and out of iCloud, and puts in it:

- `venv/`: a small Python environment holding only Solace's client
  (`solace-pubsubplus`, downloaded from PyPI);
- `trust/`: this computer's root certificates, one file each, which the
  connection is verified against;
- `scds.env`: the connection details, readable only by you.

Open `data.nosync/swim-trial/scds.env` and fill in its values. Copy them
exactly:

| In `scds.env` | In the approval email |
| --- | --- |
| `SCDS_HOST` | JMS Connection URL, for example `tcps://ems4.swim.faa.gov:55443` |
| `SCDS_VPN` | Message VPN: `STDDS` |
| `SCDS_USERNAME` | Connection Username |
| `SCDS_PASSWORD` | Connection Password, on the subscription's page |
| `SCDS_QUEUE` | Queue Name |

Three things went wrong on the first try here:

- **The Connection Username is not the email address you sign in with.** In
  the one subscription seen it was that address with the `@` replaced by a
  full stop.
- **The Connection Password is not the portal password.** It belongs to the
  subscription.
- **The host differs between subscriptions.** Use the one in your email.

With any of these wrong the broker answers `401` and the recorder stops
without trying again. The file holds a password, so keep it out of git, chat
and shared folders.

To use another working folder, set `SWIM_TRIAL_DIR` to it for every command.

## 3. Record

```bash
swim-trial/swim.sh record
```

It runs for 48 hours unless told otherwise (`--hours 24`), and stops cleanly
on Ctrl-C. Starting it again adds to the same recording. Run one recorder at
a time: each message goes to one reader, so two recordings would both have
holes.

If the first connection gets no answer, the recorder tries again every 15
seconds, up to 20 times. The first start here timed out and the next one
connected at once; a local firewall was the suspected cause. A refused
sign-in is never tried again.

In the first few minutes, look at `data.nosync/swim-trial/tais/status.json`:

- `track_messages_by_facility` should list `MSY` with a growing count: about
  170 a minute on the first run. If it lists other facilities and never
  `MSY`, the subscription's filter is not what was asked for.
- `lag_seconds` should stay small: it was about one second. A growing lag
  means the connection has dropped; the recorder keeps retrying.
- `counts` shows records seen and kept by kind.

## 4. Read the result

```bash
swim-trial/swim.sh summary
```

Counts the records over the city by kind:

| Kind | Meaning |
| --- | --- |
| `tracked_transponder` | Ordinary traffic. Shows the feed works. |
| `tracked_no_transponder` | The radar is following something that answers no interrogation. |
| `untracked_no_transponder` | A radar return that never became a track. |
| `untracked_transponder` | A transponder reply that never became a track. |

The two untracked kinds are expected to stay at zero: every record on the
first run carried a track number.

Each record is one update of a track, and the feed marks it `active`,
`coasting` or `drop`. Only an active update is a detection. A coasting update
repeats the last position while the radar waits for the target to come back,
and a drop ends the track. The summary gives, for the records with no
transponder, the number of updates by status and the number of detections.
The speeds, the hours and the longest runs are of detections only.

```bash
swim-trial/swim.sh match
```

Downloads the logged flights of the recorded period from the city's flight
layer. For each one it counts the detections with no transponder within 750 m
of the logged path while the drone was airborne, and in a control period: the
hour before takeoff and the hour after landing, leaving out the 13 minutes
after landing and any time another logged flight was up. Only time the
recorder was really receiving counts.

**NOPD posts flights late.** Run `match` again a few days after recording,
when the flights of those days have appeared.

How to read it:

- **No detections with no transponder near any logged path.** The radar
  forms no track on the drones. This route is closed.
- **Some, but about as many in the control hour as while airborne.** They
  are something else: birds, clutter, other aircraft. One or two days hold
  few flights, so a small difference means nothing either way.
- **Clearly more while airborne, across most flights.** Worth building a
  live detector on this feed.

A record with no logged flight is not noise. It may be an aircraft the log
does not list, which is what this project exists to find.

## What the first run showed

A three-minute test on 2026-12-04, before the long recording was started:

- The subscription delivers `MSY` only, as track messages
  (`TATrackAndFlightPlan`) and status messages (`TAStatus`).
- **The feed carries tracks with no transponder.** Of 2,061 track records
  across the whole of MSY's coverage, 384 had none: no beacon code, no
  aircraft address, no ADS-B, no flight plan. Their speeds ran from 13 to
  499 kt and none reported an altitude.
- **The feed carries tracks only.** A radar return that never became a track
  does not appear. A drone has to be picked up by the radar's tracker to be
  in the feed at all.
- Over the city in those three minutes there were two tracks with no
  transponder, both at the western edge of the box near the airport, at
  about 62 kt and 101 kt. Each had one active update, then coasted, then was
  dropped.

None of this says what the tracks were. That needs the long recording and
the logged flights.

## What ends up in the working folder

| Path | What it is |
| --- | --- |
| `scds.env` | Connection details and password |
| `trust/`, `venv/` | Certificates and the Python environment |
| `tais/tais-YYYYMMDDTHH-RUN.jsonl.gz` | The records kept, one file per hour (UTC) and run of the recorder |
| `tais/status.json` | Progress, rewritten every minute |
| `tais/coverage.jsonl` | When the recorder was receiving |
| `tais/record.log` | The recorder's log |
| `tais/samples/` | The first raw messages of each kind |
| `tais/summary.json`, `tais/match.json` | Output of the two steps above |

## What has and has not been checked

Checked, without the FAA:

- `swim-trial/swim.sh dry-run` runs the writer, the summary and the
  comparison on a made-up recording built around a real logged flight.
- `swim-trial/swim.sh check-tls` points the recorder at a TLS server on this
  computer and confirms that a certificate from the wrong authority is
  refused, one from the right authority is trusted, and the password appears
  in no error or log.
- The certificates of two FAA brokers (`ems2.swim.faa.gov` and
  `ems4.swim.faa.gov`) verify against the `trust/` folder.
- The unit tests in `tests/test_tais.py` and `tests/test_swim.py`.

Checked against the live feed on 2026-12-04:

- Signing in, attaching to the queue and receiving messages.
- The layout of the messages. It was first taken from a public third-party
  client; the live messages match what `src/droneradar/tais.py` reads. A
  track with no transponder has no `reportedBeaconCode` element at all, and
  an aircraft address of `000000`.
- That `MSY` is in the feed under that name.

Not checked:

- Whether any track with no transponder is a drone. That is the trial.
- A full run on the live feed. Reconnecting after a dropped connection and
  stopping at the data limit have only been tested with stand-ins.
- The FAA's terms of use.

## Things to know

- **Solace's client tells the broker who is running it.** It sends this
  computer's name and your login name when it connects. No setting was found
  that stops it. The recorder does replace the client name and description
  it would otherwise send.
- **Records with no position are not stored.** They are counted in
  `status.json` and sampled. If there are many, the samples will show what
  coordinates they carry instead.
- **Only records over the city are kept**: the box 29.85 to 30.15 N,
  90.25 to 89.80 W, which stops short of the airport itself.
- **Coasting and drop updates are stored but not counted** by `summary` or
  `match` as detections.
- Settings are the `SWIM_*` names at the end of `src/droneradar/config.py`.

## Running it without this script

`swim.sh` only sets paths. The steps are subcommands of one module, which
needs nothing installed but Solace's client:

```bash
PYTHONPATH=src python -m droneradar.swim --out tais --trust trust record --env scds.env
```

A copy of this folder that has its own `src/droneradar/` inside it runs by
itself, using that copy of the code and its own folder as the working folder.
