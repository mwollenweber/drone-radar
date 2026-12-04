# FAA terminal-track trial

**Status: built and tested without the FAA. Not yet run against the live feed.**

## The question

The public weather radars do not show NOPD's drones (see
[REPORT.md](../REPORT.md)). One other radar covers the city at drone heights:
the FAA's airport surveillance radar at Louis Armstrong airport. The FAA
publishes what each approach-control radar system is tracking, live and free,
through its SWIM Cloud Distribution Service (SCDS): the TAIS service of the
STDDS product.

An NOPD drone carries no transponder that this radar reads. It could be in
the feed only as a record with no beacon code. Two things are not known:

1. Does the feed carry records with no transponder for New Orleans approach
   control (`MSY`) at all?
2. If it does, are any of them the drones? Airport radars of this kind are
   designed to suppress small, slow targets such as birds, and the logged
   flights are 6 to 32 km from it.

The trial records the feed for a day or two and answers both. The odds are
not good, but it is free and takes little effort.

## What you need

- A free SCDS account with a TAIS subscription (next section).
- Python 3.11 or later and the `openssl` program.
- A computer that stays on while it records. `swim.sh` stops a Mac from
  idle-sleeping; closing the lid still puts it to sleep.

## 1. Get a subscription

These steps follow the FAA's 2019 SCDS user guide. The portal may have
changed since.

1. Create an account at <https://portal.swim.faa.gov/home> and confirm it by
   email.
2. On the Subscriptions page, create a subscription. Choose product
   **STDDS**, then service **TAIS**.
3. If the filter step offers a facility or location filter, choose **MSY**.
   Without it the queue receives every facility in the country, by one
   estimate about 260 GB a day. The recorder throws the rest away and stops
   by itself at 50 GB (`--max-gb`), but a filtered subscription is far
   lighter. A subscription cannot be edited afterwards, only removed and
   requested again.
4. Give it a name and a reason, and accept the terms. Read them: they are
   your agreement with the FAA, and this trial was written without a checked
   copy of them. Read them again before passing a recording to anyone.
5. When the subscription is approved, open its **Connection Details** tab.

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

Open `data.nosync/swim-trial/scds.env` and replace the three placeholders
with the values from the Connection Details tab. Check the host and VPN
against it too. Copy them exactly. The file holds a password, so keep it out
of git, chat and shared folders.

To use another working folder, set `SWIM_TRIAL_DIR` to it for every command.

## 3. Record

```bash
swim-trial/swim.sh record
```

It runs for 48 hours unless told otherwise (`--hours 24`), and stops cleanly
on Ctrl-C. Starting it again adds to the same recording.

In the first few minutes, look at `data.nosync/swim-trial/tais/status.json`:

- `track_messages_by_facility` should list `MSY` with a growing count. If it
  lists other facilities and never `MSY`, the feed names New Orleans
  differently or does not carry it; the names it does list are the clue.
- `lag_seconds` should stay small. A growing lag means the connection has
  dropped; the recorder keeps retrying.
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

It also gives the speeds of the records with no transponder and the longest
runs of tracked ones.

```bash
swim-trial/swim.sh match
```

Downloads the logged flights of the recorded period from the city's flight
layer. For each one it counts the records with no transponder within 750 m of
the logged path while the drone was airborne, and in a control period: the
hour before takeoff and the hour after landing, leaving out the 13 minutes
after landing and any time another logged flight was up. Only time the
recorder was really receiving counts.

**NOPD posts flights late.** Run `match` again a few days after recording,
when the flights of those days have appeared.

How to read it:

- **No records with no transponder at all.** The feed does not carry them
  for New Orleans, or the radar forms none over the city. This route is
  closed.
- **Some, but about as many in the control hour as while airborne.** They
  are something else: birds, clutter, other aircraft. One or two days hold
  few flights, so a small difference means nothing either way.
- **Clearly more while airborne, across most flights.** Worth building a
  live detector on this feed.

A record with no logged flight is not noise. It may be an aircraft the log
does not list, which is what this project exists to find.

## What ends up in the working folder

| Path | What it is |
| --- | --- |
| `scds.env` | Connection details and password |
| `trust/`, `venv/` | Certificates and the Python environment |
| `tais/tais-YYYYMMDDTHH.jsonl.gz` | The records kept, one file per hour (UTC) |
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
- The FAA broker's certificate (`ems2.swim.faa.gov`) verifies against the
  `trust/` folder.
- The unit tests in `tests/test_tais.py` and `tests/test_swim.py`.

Not checked, because it needs an account:

- Signing in, attaching to the queue and receiving messages.
- The layout of the messages. It was taken from a public third-party client,
  not from the FAA's schema. The raw samples are saved so it can be checked;
  if the fields differ, `src/droneradar/tais.py` needs correcting.
- That `MSY` is in the feed under that name.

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
- Settings are the `SWIM_*` names at the end of `src/droneradar/config.py`.

## Running it without this script

`swim.sh` only sets paths. The steps are subcommands of one module, which
needs nothing installed but Solace's client:

```bash
PYTHONPATH=src python -m droneradar.swim --out tais --trust trust record --env scds.env
```

A copy of this folder that has its own `src/droneradar/` inside it runs by
itself, using that copy of the code and its own folder as the working folder.
