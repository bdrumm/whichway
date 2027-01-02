# Subway reliability brief — Jan 01, 2027

## Lines losing the most time (62 days of observed trains)
- **SI southbound**: 17% of stop arrivals ≥5 min late, 15.6 min lost per trip, worst at Stapleton (+120 s), peak headway CV 0.42
- **Q southbound**: 26% of stop arrivals ≥5 min late, 6.3 min lost per trip, worst at DeKalb Av (+134 s), peak headway CV 0.61
- **N northbound**: 21% of stop arrivals ≥5 min late, 7.6 min lost per trip, worst at Whitehall St-South Ferry (+56 s), peak headway CV 0.59
- Most reliable: **GS N** (0% ≥5 min late, 0.0 min lost per trip)

## Transfers and routes
- *4 Av-9 St → 14 St-8 Av (F to W 4 St, then A/C/E)*: F and A/C/E lateness at W 4 St-Wash Sq move together (Spearman +0.33, p=0.000, 815 bins). Both lines are disrupted (mean lateness ≥4 min) in the same 15 min 1.8× more often than chance. The correlation peaks when A/C/E leads by 15 min, so A/C/E delays precede F delays.
- *4 Av-9 St → 14 St-8 Av (F to W 4 St, then A/C/E)*: F trains that would reach Carroll St within 180 s behind a G lose 95 s more there than free-running F trains (95% CI 8–265 s, p=0.000); 29% of F trips are in that situation, and when that G is itself ≥3 min late the loss is 108 s.
- *4 Av-9 St → 14 St-8 Av (F to Jay St, cross-platform to A/C)*: A trains that would reach Canal St within 180 s behind a C lose 176 s more there than free-running A trains (95% CI 1–437 s, p=0.046); 30% of A trips are in that situation, and when that C is itself ≥3 min late the loss is 189 s.
- *4 Av-9 St → 14 St-8 Av (F to Jay St, cross-platform to A/C)*: F and A/C lateness at Jay St-MetroTech move together (Spearman +0.25, p=0.000, 794 bins). Both lines are disrupted (mean lateness ≥4 min) in the same 15 min 1.7× more often than chance.
- *4 Av-9 St → 14 St-8 Av (F to Jay St, cross-platform to A/C)*: F trains that would reach Carroll St within 180 s behind a G lose 95 s more there than free-running F trains (95% CI 8–265 s, p=0.000); 29% of F trips are in that situation, and when that G is itself ≥3 min late the loss is 108 s.
- *4 Av-9 St → 14 St-8 Av (R to Jay St, then A/C)*: A trains that would reach Canal St within 180 s behind a C lose 176 s more there than free-running A trains (95% CI 1–437 s, p=0.046); 30% of A trips are in that situation, and when that C is itself ≥3 min late the loss is 189 s.

## Terminals
- 35709 terminal turns matched: 14% of trips arrive ≥5 min late at the terminal and 22% of those leave late again; median 6.7 min recovered at the terminal

## Alerts
- 863 unplanned alerts studied: trains showed the problem 25 min before the alert was posted; peak excess 1.6 min; service back to normal 30 min after posting

## Disruption climatology
- Archive since 2020: 396 unplanned disruption events per week system-wide; most on A (57.1/wk), F (44.7/wk), 2 (40.3/wk); top cause rolling_stock (35%)

## Prediction model
- Arrival model: 57 s mean error vs 68 s for the schedule and 72 s for the MTA countdown ETA (41% better); 80% range covers 80% of outcomes; trained on 1,200,000 rows

## Holds
- 1799 holds per day (trains stopped ≥ 2.5 min at a station, origin terminals excluded) over 30 days; most held minutes at H19N (H), Atlantic Av-Barclays Ctr (D/N/Q/R/W), Canal St (N/Q/R). Of 13485 long holds (≥ 5 min), 44% had an unplanned alert for the line, posted a median 15 min after the hold began

## Live forecast accuracy
- Live forecasts scored against 22,059 observed arrivals (482 snapshots, 15 days): MTA feed 1.6 min mean error, model 2.0 min, simulation 2.6 min; the model was closer than the feed 57% of the time

---
Generated 2027-01-01T23:12-05:00 from the published analyses; details on each page of the app.