# Release notes

## 2026-12-18 · A clearer e-paper display

- Added an optional German word clock with an 11 × 3 grid of words and small dots and four minute dots. Only the dots refresh between dashboard updates.
- Added optional adaptive refresh for compatible V2 panels. Small changes use a faster full-screen update between regular contrast refreshes. The panel sleeps after each write.
- The two-hour outlook counts down to the first wet 15-minute interval. It uses snowfall for that interval to distinguish snow from rain and shows **2 Std. trocken** when the full window is dry. The countdown is an estimate.
- The clock and temperature use rounded Allo numerals. Station names carry more weight than destinations, and departure and arrival times share a fixed column.
- Line badges distinguish subway rectangles, S-Bahn capsules, slanted trams, outlined buses and clipped-corner trains. The board uses line names and numbers when the feed omits vehicle types, so special services can be misclassified.
- Each stop gets more space. The date drops the year, and the forecast drops repeated hour suffixes and dotted guides.
- The board hides zero precipitation totals and shows the feels-like temperature only when it differs after rounding. Rain and snow alerts, stale weather warnings and gate warnings remain visible.
- **Offline** under Arbeitsweg means travel times use configured estimates. When only one route falls back, an asterisk marks it.

### Updating the Pi

Keep your existing private settings and traffic key. Run `git pull --ff-only` from the project directory and restart the service with `sudo systemctl restart statusboard.service`. See the README to enable adaptive refresh. Traffic limits are unchanged.
