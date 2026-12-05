# Subway reliability brief — Dec 05, 2026

## Lines losing the most time (35 days of observed trains)
- **N northbound**: 81% of stop arrivals ≥5 min late, 3.9 min lost per trip, worst at Astoria Blvd (+88 s)
- **Q northbound**: 33% of stop arrivals ≥5 min late, 9.2 min lost per trip, worst at 14 St-Union Sq (+116 s), peak headway CV 0.88
- **Q southbound**: 25% of stop arrivals ≥5 min late, 7.5 min lost per trip, worst at W 8 St-NY Aquarium (+77 s), peak headway CV 0.66
- Most reliable: **GS S** (0% ≥5 min late, 0.0 min lost per trip)

## Transfers and routes
- *4 Av-9 St → 14 St-8 Av (F to W 4 St, then A/C/E)*: A F arriving ≥3 min late at W 4 St-Wash Sq (mean 189.4 min late, n=63) costs riders 1.7 min more downstream than an on-time arrival: 1.4 min at the transfer and 0.3 min on the A/C/E ride.
- *4 Av-9 St → 14 St-8 Av (F to W 4 St, then A/C/E)*: When the F arrives ≥3 min late, the connection wait is +1.4 min vs an on-time arrival (95% CI +0.4 to +2.4, p=0.007, n=63 late / 97 on time); missed connections 72% vs 8%; each minute of F lateness adds about 8 s of A/C/E wait.
- *4 Av-9 St → 14 St-8 Av (F to W 4 St, then A/C/E)*: F and A/C/E lateness at W 4 St-Wash Sq move together (Spearman +0.23, p=0.000, 782 bins). Both lines are disrupted (mean lateness ≥4 min) in the same 15 min 1.6× more often than chance.
- *4 Av-9 St → 14 St-8 Av (F to W 4 St, then A/C/E)*: F trains that would reach Carroll St within 180 s behind a G lose 115 s more there than free-running F trains (95% CI 8–326 s, p=0.000); 29% of F trips are in that situation, and when that G is itself ≥3 min late the loss is 146 s.
- *4 Av-9 St → 14 St-8 Av (F to Jay St, cross-platform to A/C)*: F and A/C lateness at Jay St-MetroTech move together (Spearman +0.14, p=0.000, 739 bins). Both lines are disrupted (mean lateness ≥4 min) in the same 15 min 1.6× more often than chance.
- *4 Av-9 St → 14 St-8 Av (F to Jay St, cross-platform to A/C)*: F trains that would reach Carroll St within 180 s behind a G lose 115 s more there than free-running F trains (95% CI 8–326 s, p=0.000); 29% of F trips are in that situation, and when that G is itself ≥3 min late the loss is 146 s.

## Terminals
- 29697 terminal turns matched: 15% of trips arrive ≥5 min late at the terminal and 21% of those leave late again; median 7.1 min recovered at the terminal

## Alerts
- 477 unplanned alerts studied: trains showed the problem 25 min before the alert was posted; peak excess 1.8 min; service back to normal 35 min after posting

## Disruption climatology
- Archive since 2020: 396 unplanned disruption events per week system-wide; most on A (55.4/wk), F (43.6/wk), 2 (41.1/wk); top cause rolling_stock (34%)

## Prediction model
- Arrival model: 71 s mean error vs 86 s for the schedule and 89 s for the MTA countdown ETA (31% better); 80% range covers 80% of outcomes; trained on 1,200,000 rows

## Holds
- 1874 holds per day (trains stopped ≥ 2.5 min at a station, origin terminals excluded) over 30 days; most held minutes at H19N (H), Franklin Av (FS), Atlantic Av-Barclays Ctr (D/N/R/W). Of 13714 long holds (≥ 5 min), 38% had an unplanned alert for the line, posted a median 12 min after the hold began

## Live forecast accuracy
- Live forecasts scored against 11,876 observed arrivals (287 snapshots, 14 days): MTA feed 1.6 min mean error, model 1.5 min, simulation 2.5 min; the model was closer than the feed 56% of the time

---
Generated 2026-12-05T12:56-05:00 from the published analyses; details on each page of the app.