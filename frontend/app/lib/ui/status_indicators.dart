/// Header status annunciators — the cockpit's "instrument lights" for the
/// three subsystems a pilot must see at a glance, left to right: **GPS**
/// (location pin), **ADS-B feed** (GDL 90 tower), **audio capture** (mic).
///
/// Visual language (fail-visible, matching the product's annunciator grammar):
/// * green icon — verified working right now;
/// * red icon with a diagonal slash — NOT working, or unverifiable (daemon
///   link down). The exact reason lives in Settings → Diagnostics
///   ("GPS Status" / "ADS-B (GDL 90)" / "Audio Capture" rows); tapping either
///   light opens that tab.
///
/// The slash is painted (not a Material `_off` glyph) so all indicators share
/// one identical stroke treatment, and a dark halo under the stroke keeps it
/// legible over the icon's own lines on the header surface.
library;

import 'package:flutter/material.dart';

import '../state/cockpit_controller.dart';
import '../theme/tokens.dart';

class StatusIndicators extends StatelessWidget {
  const StatusIndicators({
    super.key,
    required this.controller,
    required this.compact,
    required this.onTap,
  });

  final CockpitController controller;
  final bool compact;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    final c = controller;
    final gap = compact ? 0.0 : 4.0;
    return Row(
      mainAxisSize: MainAxisSize.min,
      children: [
        StatusLight(
          key: const Key('status_gps_indicator'),
          icon: Icons.location_on_rounded,
          label: 'GPS',
          status: c.gpsStatus,
          statusText: c.gpsStatusText,
          compact: compact,
          onTap: onTap,
        ),
        SizedBox(width: gap),
        StatusLight(
          key: const Key('status_adsb_indicator'),
          icon: Icons.cell_tower_rounded,
          label: 'ADS-B',
          status: c.adsbStatus,
          statusText: c.adsbStatusText,
          compact: compact,
          onTap: onTap,
        ),
        SizedBox(width: gap),
        StatusLight(
          key: const Key('status_audio_indicator'),
          icon: Icons.mic_rounded,
          label: 'Audio',
          status: c.audioStatus,
          statusText: c.audioStatusText,
          compact: compact,
          onTap: onTap,
        ),
      ],
    );
  }
}

/// One annunciator light: icon (+ slash when not ok) inside a full-size touch
/// target, with hover tooltip and screen-reader semantics.
class StatusLight extends StatelessWidget {
  const StatusLight({
    super.key,
    required this.icon,
    required this.label,
    required this.status,
    required this.statusText,
    required this.compact,
    required this.onTap,
  });

  final IconData icon;
  final String label;
  final SubsystemStatus status;
  final String statusText;
  final bool compact;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    final ok = status == SubsystemStatus.ok;
    final color = ok ? CockpitTokens.liveGreen : CockpitTokens.errorRed;
    final iconSize = compact ? 21.0 : 25.0;

    return Semantics(
      container: true,
      button: true,
      label: '$label status',
      value: statusText,
      child: Tooltip(
        message: '$label: $statusText',
        preferBelow: false,
        child: ConstrainedBox(
          constraints: const BoxConstraints(
            minWidth: CockpitTokens.minTouchTarget,
            minHeight: CockpitTokens.minTouchTarget,
          ),
          child: Material(
            color: Colors.transparent,
            child: InkWell(
              borderRadius: BorderRadius.circular(10),
              onTap: onTap,
              child: Center(
                child: SizedBox(
                  width: iconSize,
                  height: iconSize,
                  child: Stack(
                    alignment: Alignment.center,
                    children: [
                      Icon(icon, size: iconSize, color: color),
                      if (!ok)
                        CustomPaint(
                          size: Size.square(iconSize),
                          painter: _SlashPainter(color: color),
                        ),
                    ],
                  ),
                ),
              ),
            ),
          ),
        ),
      ),
    );
  }
}

/// Diagonal "crossed out" stroke, top-left → bottom-right (the Material `_off`
/// glyph convention), with a surface-colored halo so it stays legible over the
/// icon's own strokes.
class _SlashPainter extends CustomPainter {
  const _SlashPainter({required this.color});

  final Color color;

  @override
  void paint(Canvas canvas, Size size) {
    final inset = size.width * 0.05;
    final start = Offset(inset, inset);
    final end = Offset(size.width - inset, size.height - inset);

    final halo = Paint()
      ..color = CockpitTokens.surface.withValues(alpha: 0.92)
      ..strokeWidth = size.width * 0.24
      ..strokeCap = StrokeCap.round
      ..style = PaintingStyle.stroke;
    canvas.drawLine(start, end, halo);

    final slash = Paint()
      ..color = color
      ..strokeWidth = size.width * 0.115
      ..strokeCap = StrokeCap.round
      ..style = PaintingStyle.stroke;
    canvas.drawLine(start, end, slash);
  }

  @override
  bool shouldRepaint(_SlashPainter oldDelegate) => oldDelegate.color != color;
}