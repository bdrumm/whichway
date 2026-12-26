# Subway reliability brief — Dec 26, 2026

## Lines losing the most time (56 days of observed trains)
- **SI southbound**: 23% of stop arrivals ≥5 min late, 15.6 min lost per trip, worst at St George (+699 s), peak headway CV 0.43
- **N northbound**: 24% of stop arrivals ≥5 min late, 9.9 min lost per trip, worst at Astoria Blvd (+79 s), peak headway CV 0.62
- **F northbound**: 22% of stop arrivals ≥5 min late, 8.1 min lost per trip, worst at 47-50 Sts-Rockefeller Ctr (+129 s), peak headway CV 0.62
- Most reliable: **GS N** (0% ≥5 min late, 0.0 min lost per trip)

## Transfers and routes
- *4 Av-9 St → 14 St-8 Av (F to W 4 St, then A/C/E)*: When the F arrives ≥3 min late, the connection wait is +1.2 min vs an on-time arrival (95% CI +0.2 to +2.1, p=0.003, n=94 late / 143 on time); missed connections 73% vs 5%; each minute of F lateness adds about 5 s of A/C/E wait.
- *4 Av-9 St → 14 St-8 Av (F to W 4 St, then A/C/E)*: F and A/C/E lateness at W 4 St-Wash Sq move together (Spearman +0.33, p=0.000, 785 bins). Both lines are disrupted (mean lateness ≥4 min) in the same 15 min 1.6× more often than chance.
- *4 Av-9 St → 14 St-8 Av (F to Jay St, cross-platform to A/C)*: F and A/C lateness at Jay St-MetroTech move together (Spearman +0.21, p=0.000, 763 bins). Both lines are disrupted (mean lateness ≥4 min) in the same 15 min 1.4× more often than chance.
- *4 Av-9 St → 14 St-8 Av (R to Jay St, then A/C)*: R trains that would reach Atlantic Av-Barclays Ctr within 180 s behind a D in the evening/night lose 379 s more there than free-running R trains (95% CI 0–1121 s, p=0.029); 27% of R trips are in that situation, and when that D is itself ≥3 min late the loss is 399 s.
- *4 Av-9 St → 14 St-8 Av (R to Jay St, then A/C)*: R trains that would reach Atlantic Av-Barclays Ctr within 180 s behind a N in the evening/night lose 356 s more there than free-running R trains (95% CI 2–1053 s, p=0.013); 22% of R trips are in that situation, and when that N is itself ≥3 min late the loss is 375 s.
- *4 Av-9 St → 14 St-8 Av (R to Jay St, then A/C)*: R and A/C lateness at Jay St-MetroTech move together (Spearman +0.07, p=0.077, 719 bins). Both lines are disrupted (mean lateness ≥4 min) in the same 15 min 1.7× more often than chance. The correlation peaks when R leads by 30 min, so R delays precede A/C delays.

## Terminals
- 34261 terminal turns matched: 17% of trips arrive ≥5 min late at the terminal and 22% of those leave late again; median 6.9 min recovered at the terminal

## Alerts
- 762 unplanned alerts studied: trains showed the problem 28 min before the alert was posted; peak excess 1.9 min; service back to normal 40 min after posting

## Disruption climatology
- Archive since 2020: 396 unplanned disruption events per week system-wide; most on A (57.1/wk), F (44.6/wk), 2 (40.2/wk); top cause rolling_stock (35%)

## Prediction model
- Arrival model: 67 s mean error vs 80 s for the schedule and 89 s for the MTA countdown ETA (38% better); 80% range covers 80% of outcomes; trained on 1,200,000 rows

## Holds
- 1565 holds per day (trains stopped ≥ 2.5 min at a station, origin terminals excluded) over 30 days; most held minutes at H19N (H), Franklin Av (FS), Atlantic Av-Barclays Ctr (D/N/Q/R/W). Of 11546 long holds (≥ 5 min), 44% had an unplanned alert for the line, posted a median 15 min after the hold began

## Live forecast accuracy
- Live forecasts scored against 19,274 observed arrivals (411 snapshots, 14 days): MTA feed 1.7 min mean error, model 2.0 min, simulation 2.8 min; the model was closer than the feed 56% of the time

---
Generated 2026-12-26T12:07-05:00 from the published analyses; details on each page of the app.