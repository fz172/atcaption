/// Log / dBFS mapping helpers for the gate squelch threshold slider (§4 #6, Q14).
///
/// The daemon stores `squelch` as linear normalized RMS in `[0.0005, 1.0]`
/// (default `0.0063`, ≈ `-44 dBFS`). Mapping the UI slider to `[-54, -12] dBFS`
/// (`~0.002–0.251` RMS) keeps typical cockpit noise thresholds spread evenly
/// across the track instead of cramped in the bottom 10%.
library;

import 'dart:math' as math;

const double squelchMinDbfs = -54.0;
const double squelchMaxDbfs = -12.0;
const double squelchMinRms = 0.0005;
const double squelchMaxRms = 1.0;
const double squelchDefaultRms = 0.0063;
const int squelchSliderDivisions = 42; // 1 dB steps across [-54, -12]

double rmsToDbfs(double rms) {
  if (!rms.isFinite || rms <= 0) {
    return squelchMinDbfs;
  }
  final db = 20.0 * (math.log(rms) / math.ln10);
  return db.clamp(squelchMinDbfs, squelchMaxDbfs).toDouble();
}

double dbfsToRms(double dbfs) {
  if (!dbfs.isFinite) {
    return squelchDefaultRms;
  }
  final clampedDb = dbfs.clamp(squelchMinDbfs, squelchMaxDbfs).toDouble();
  final rms = math.pow(10.0, clampedDb / 20.0).toDouble();
  return rms.clamp(squelchMinRms, squelchMaxRms).toDouble();
}

String formatSquelchLabel(double rms) {
  final db = rmsToDbfs(rms).round();
  final clampedRms = rms.clamp(squelchMinRms, squelchMaxRms).toDouble();
  return '$db dBFS (${clampedRms.toStringAsFixed(3)})';
}
