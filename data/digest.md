# Subway reliability brief — Dec 19, 2026

## Lines losing the most time (48 days of observed trains)
- **SI southbound**: 31% of stop arrivals ≥5 min late, 11.4 min lost per trip, worst at Stapleton (+60 s), peak headway CV 1.19
- **N northbound**: 25% of stop arrivals ≥5 min late, 9.8 min lost per trip, worst at Astoria Blvd (+69 s), peak headway CV 0.63
- **F southbound**: 25% of stop arrivals ≥5 min late, 8.0 min lost per trip, worst at W 8 St-NY Aquarium (+104 s), peak headway CV 0.78
- Most reliable: **GS N** (0% ≥5 min late, 0.0 min lost per trip)

## Transfers and routes
- *4 Av-9 St → 14 St-8 Av (F to W 4 St, then A/C/E)*: F and A/C/E lateness at W 4 St-Wash Sq move together (Spearman +0.25, p=0.000, 770 bins). Both lines are disrupted (mean lateness ≥4 min) in the same 15 min 1.8× more often than chance.
- *4 Av-9 St → 14 St-8 Av (F to Jay St, cross-platform to A/C)*: F and A/C lateness at Jay St-MetroTech move together (Spearman +0.15, p=0.000, 750 bins). Both lines are disrupted (mean lateness ≥4 min) in the same 15 min 1.5× more often than chance.
- *4 Av-9 St → 14 St-8 Av (F to Jay St, cross-platform to A/C)*: A trains that would reach Canal St within 180 s behind a C in the weekend lose 89 s more there than free-running A trains (95% CI 19–251 s, p=0.000); 20% of A trips are in that situation, and when that C is itself ≥3 min late the loss is 136 s.
- *4 Av-9 St → 14 St-8 Av (R to Jay St, then A/C)*: R and A/C lateness at Jay St-MetroTech move together (Spearman +0.03, p=0.364, 687 bins). Both lines are disrupted (mean lateness ≥4 min) in the same 15 min 1.7× more often than chance. The correlation peaks when R leads by 30 min, so R delays precede A/C delays.
- *4 Av-9 St → 14 St-8 Av (R to Jay St, then A/C)*: A trains that would reach Canal St within 180 s behind a C in the weekend lose 89 s more there than free-running A trains (95% CI 19–251 s, p=0.000); 20% of A trips are in that situation, and when that C is itself ≥3 min late the loss is 136 s.
- *14 St-8 Av → 4 Av-9 St (A/C/E to W 4 St, then F)*: A/C/E and F lateness at W 4 St-Wash Sq move together (Spearman +0.52, p=0.000, 764 bins). Both lines are disrupted (mean lateness ≥4 min) in the same 15 min 1.9× more often than chance.

## Terminals
- 33328 terminal turns matched: 17% of trips arrive ≥5 min late at the terminal and 22% of those leave late again; median 6.8 min recovered at the terminal

## Alerts
- 642 unplanned alerts studied: trains showed the problem 30 min before the alert was posted; peak excess 2.0 min; service back to normal 30 min after posting

## Disruption climatology
- Archive since 2020: 395 unplanned disruption events per week system-wide; most on A (56.9/wk), F (44.3/wk), 2 (40.0/wk); top cause rolling_stock (35%)

## Prediction model
- Arrival model: 68 s mean error vs 82 s for the schedule and 101 s for the MTA countdown ETA (31% better); 80% range covers 80% of outcomes; trained on 1,200,000 rows

## Holds
- 1406 holds per day (trains stopped ≥ 2.5 min at a station, origin terminals excluded) over 30 days; most held minutes at H19N (H), Franklin Av (FS), Atlantic Av-Barclays Ctr (D/N/Q/R/W). Of 10358 long holds (≥ 5 min), 46% had an unplanned alert for the line, posted a median 14 min after the hold began

## Live forecast accuracy
- Live forecasts scored against 12,251 observed arrivals (279 snapshots, 14 days): MTA feed 1.6 min mean error, model 1.5 min, simulation 3.0 min; the model was closer than the feed 56% of the time

---
Generated 2026-12-19T06:31-05:00 from the published analyses; details on each page of the app.