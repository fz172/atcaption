import 'package:flutter_test/flutter_test.dart';

import 'package:atcaption_ui/state/squelch_scale.dart';

void main() {
  test('RMS <-> dBFS round-trips within tolerance and clamps bounds', () {
    expect(rmsToDbfs(0.02), closeTo(-33.979, 0.01));
    expect(dbfsToRms(-34.0), closeTo(0.01995, 0.001));

    // Extreme values clamp cleanly.
    expect(rmsToDbfs(0.0), squelchMinDbfs);
    expect(rmsToDbfs(-1.0), squelchMinDbfs);
    expect(rmsToDbfs(1.0), squelchMaxDbfs);
    expect(dbfsToRms(-100.0), closeTo(0.001995, 0.0001));
    expect(dbfsToRms(0.0), closeTo(0.25118, 0.0001));
  });

  test('formatSquelchLabel prints dBFS and RMS', () {
    expect(formatSquelchLabel(0.02), '-34 dBFS (0.020)');
    expect(formatSquelchLabel(squelchDefaultRms), '-44 dBFS (0.006)');
  });
}
