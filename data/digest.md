# Subway reliability brief — Dec 12, 2026

## Lines losing the most time (41 days of observed trains)
- **N northbound**: 57% of stop arrivals ≥5 min late, 5.2 min lost per trip, worst at Astoria Blvd (+78 s)
- **N southbound**: 30% of stop arrivals ≥5 min late, 6.7 min lost per trip, worst at 86 St (+75 s), peak headway CV 0.64
- **Q northbound**: 28% of stop arrivals ≥5 min late, 6.6 min lost per trip, worst at Newkirk Plaza (+46 s), peak headway CV 0.33
- Most reliable: **GS S** (0% ≥5 min late, 0.0 min lost per trip)

## Transfers and routes
- *4 Av-9 St → 14 St-8 Av (F to W 4 St, then A/C/E)*: F trains that would reach Carroll St within 180 s behind a G lose 110 s more there than free-running F trains (95% CI 4–316 s, p=0.000); 31% of F trips are in that situation, and when that G is itself ≥3 min late the loss is 126 s.
- *4 Av-9 St → 14 St-8 Av (F to Jay St, cross-platform to A/C)*: F trains that would reach Carroll St within 180 s behind a G lose 110 s more there than free-running F trains (95% CI 4–316 s, p=0.000); 31% of F trips are in that situation, and when that G is itself ≥3 min late the loss is 126 s.
- *14 St-8 Av → 4 Av-9 St (A/C/E to W 4 St, then F)*: A/C/E and F lateness at W 4 St-Wash Sq move together (Spearman +0.37, p=0.000, 760 bins). Both lines are disrupted (mean lateness ≥4 min) in the same 15 min 2.5× more often than chance.

## Terminals
- 30274 terminal turns matched: 16% of trips arrive ≥5 min late at the terminal and 21% of those leave late again; median 7.2 min recovered at the terminal

## Alerts
- 534 unplanned alerts studied: trains showed the problem 30 min before the alert was posted; peak excess 1.8 min; service back to normal 30 min after posting

## Disruption climatology
- Archive since 2020: 396 unplanned disruption events per week system-wide; most on A (55.5/wk), F (43.8/wk), 2 (41.2/wk); top cause rolling_stock (34%)

## Prediction model
- Arrival model: 62 s mean error vs 75 s for the schedule and 79 s for the MTA countdown ETA (38% better); 80% range covers 80% of outcomes; trained on 1,200,000 rows

## Holds
- 1562 holds per day (trains stopped ≥ 2.5 min at a station, origin terminals excluded) over 30 days; most held minutes at H19N (H), Franklin Av (FS), Atlantic Av-Barclays Ctr (D/N/R/W). Of 11511 long holds (≥ 5 min), 43% had an unplanned alert for the line, posted a median 13 min after the hold began

## Live forecast accuracy
- Live forecasts scored against 9,298 observed arrivals (242 snapshots, 14 days): MTA feed 1.7 min mean error, model 1.5 min, simulation 2.8 min; the model was closer than the feed 56% of the time

---
Generated 2026-12-12T06:50-05:00 from the published analyses; details on each page of the app.