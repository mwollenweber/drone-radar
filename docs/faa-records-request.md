# Draft FAA records request: New Orleans approach-control radar recordings

**Status: draft. Not sent.** Written 2026-12-03.

## Why this request

The public weather-radar files do not show NOPD's drones, and the likely
reason is that the radars' own software removes small point targets before
the files are written (see "Slow drones, surveillance sweeps and other radar
sources" in [REPORT.md](../REPORT.md)). The FAA's airport surveillance radar
at New Orleans is the one other radar that covers the city at drone heights,
and its recordings are the only route found to radar plots that have not been
through a weather radar's filters.

FAA Order JO 7210.3 requires terminal radar facilities to record tracking
messages and target reports (paragraph 12-2-1) and to keep those recordings
for 45 days (paragraph 12-2-2). Paragraph 4-8-2 says FOIA requests for radar
and computer data are answered by the Service Center FOIA office and that the
data is released in its native format.

**The 45-day limit is the deadline.** On 2026-12-03 the oldest recording still
kept is from 2026-10-19. Each day that passes puts one more day of flights
out of reach, unless the request's preservation paragraph is honoured.

## What the flight log gives

[faa-records-request-windows.csv](faa-records-request-windows.csv) lists every
logged NOPD flight in this project's data that took off on or after
2026-10-19:

- 332 flights on 32 dates, 2026-10-19 to 2026-11-28 (the log's latest entry
  when it was last downloaded, 2026-12-02).
- Takeoff and landing in local time and UTC, flight length, the first point
  of the logged path, and the aircraft where the log names it (all Skydio
  X10).
- 59.6 flight-hours. With five minutes added either side and overlapping
  periods merged: 209 periods, 97.3 hours.
- Every logged path lies between 29.92 and 30.04 N and between 89.92 and
  90.16 W, 6 to 32 km east of the airport.
- The busiest dates: 2026-11-08 (31 flights), 2026-11-13 (20), 2026-11-07
  and 2026-11-03 (19 each).

## Request text

> Under the Freedom of Information Act, 5 U.S.C. 552, I request the following
> records of the New Orleans Terminal Radar Approach Control at Louis
> Armstrong New Orleans International Airport (MSY), or of whichever office
> holds its recordings.
>
> 1. The data extraction recordings of the facility's terminal automation
>    system that FAA Order JO 7210.3, paragraph 12-2-1, requires it to make,
>    namely target reports and tracking messages, for the periods in the
>    attached list (332 periods on 32 dates between 2026-10-19 and
>    2026-11-28, each from five minutes before to five minutes after the
>    times shown). This includes:
>    - target reports from primary (search) radar that have no beacon reply;
>    - tracks that are not associated with a flight plan.
>
>    If the system can select by position, the request is limited to the
>    area between latitude 29.90 and 30.05 N and longitude 89.90 and
>    90.17 W. If it cannot, please provide the recordings whole.
> 2. For each radar sensor that appears in those recordings: its name, type
>    and location (latitude, longitude and antenna height), so that reports
>    given as range and bearing can be placed on a map.
> 3. Any existing document that describes the format of the recordings.
>
> Please provide the recordings in their native electronic format, as
> paragraph 4-8-2 of the same order provides. If the facility can also
> produce a plain-text listing of the target reports with its standard
> data-reduction tool, please include it.
>
> **Preservation.** These recordings are kept for 45 days under paragraph
> 12-2-2. The earliest period requested was recorded on 2026-10-19. Please
> take steps now to preserve the recordings for the listed periods while
> this request is processed.
>
> **Fees.** [State the requester category and the most you agree to pay
> without being asked first, or ask for a fee waiver and say why.]
>
> [Name, postal address, email, telephone]

## Before sending

- **Start small if cost matters.** A first request for one busy date
  (2026-11-08, 31 flights, 6.5 flight-hours) would show what the recordings
  contain before 97 hours are paid for. The preservation paragraph should
  still cover the whole list.
- **Add newer flights.** The list stops at 2026-11-28. Download the log again
  and add any flights since.
- **Check where to file.** Not looked up for this draft: the FAA's current
  FOIA filing address or portal, and which Service Center covers Louisiana.
- **Check the facility.** Not confirmed: that approach control for New
  Orleans is at MSY and not consolidated elsewhere, which radar it uses, and
  what its automation system is called.
- **Fees are the requester's decision**, as are the name and contact details.
  None are filled in here.

## What it may and may not show

- Unknown: whether the airport radar reports a 2 kg drone at all. Its
  sensitivity is ample. Its clutter rejection and the tracker's rules for
  starting a track are the obstacles, and its beam may be above a drone 6 to
  32 km away over a city.
- Unknown: whether the recordings keep primary-radar reports that never
  became a track. Those are the ones that matter here, which is why the
  request names them.
- If the recordings do hold such reports, the test is the one used in the
  report: reports under a logged path while the drone is airborne, against
  the same path in the hour around the flight and against other flights'
  paths at the same times.
- An object in the recordings with no logged NOPD flight is not noise. It
  may be an aircraft the log does not list.

## Sources

- FAA Order JO 7210.3, chapter 12 section 2 (recording and retention):
  <https://www.faa.gov/air_traffic/publications/atpubs/foa_html/chap12_section_2.html>
- FAA Order JO 7210.3, chapter 4 section 8 (FOIA):
  <https://www.faa.gov/air_traffic/publications/atpubs/foa_html/chap4_section_8.html>
