/// Custom radiowave + AI vector mark for the ATCaption cockpit header.
library;

import 'dart:math' as math;

import 'package:flutter/material.dart';

import '../theme/tokens.dart';

class AtcaptionLogoMark extends StatelessWidget {
  const AtcaptionLogoMark({super.key, this.size = 44});

  final double size;

  @override
  Widget build(BuildContext context) {
    return Container(
      width: size,
      height: size,
      decoration: BoxDecoration(
        gradient: const RadialGradient(
          colors: [Color(0xFF132238), CockpitTokens.bg],
          radius: 0.9,
        ),
        borderRadius: BorderRadius.circular(10),
        border: Border.all(
          color: CockpitTokens.primaryAccent.withValues(alpha: 0.9),
          width: 1.5,
        ),
      ),
      child: CustomPaint(
        painter: _RadioAiLogoPainter(),
      ),
    );
  }
}

class _RadioAiLogoPainter extends CustomPainter {
  @override
  void paint(Canvas canvas, Size size) {
    final center = Offset(size.width / 2, size.height / 2);
    final unit = size.shortestSide;

    // Soft ambient AI glow behind the center sparkle.
    final glowPaint = Paint()
      ..shader = RadialGradient(
        colors: [
          CockpitTokens.alertAccent.withValues(alpha: 0.28),
          CockpitTokens.primaryAccent.withValues(alpha: 0.12),
          Colors.transparent,
        ],
      ).createShader(Rect.fromCircle(center: center, radius: unit * 0.44));
    canvas.drawCircle(center, unit * 0.44, glowPaint);

    // Symmetric concentric radiowave arcs (( * )) in sky blue.
    _drawArcPair(
      canvas,
      center: center,
      radius: unit * 0.24,
      strokeWidth: unit * 0.052,
      color: const Color(0xFF7DD3FC).withValues(alpha: 0.95),
    );
    _drawArcPair(
      canvas,
      center: center,
      radius: unit * 0.36,
      strokeWidth: unit * 0.046,
      color: CockpitTokens.primaryAccent.withValues(alpha: 0.55),
    );

    // Central 4-point AI sparkle star in amber with a bright highlight core.
    final starPath = _fourPointStar(center, outer: unit * 0.175, inner: unit * 0.048);
    canvas.drawPath(
      starPath,
      Paint()
        ..color = CockpitTokens.alertAccent
        ..style = PaintingStyle.fill,
    );
    final corePath = _fourPointStar(center, outer: unit * 0.095, inner: unit * 0.028);
    canvas.drawPath(
      corePath,
      Paint()
        ..color = const Color(0xFFFEF3C7)
        ..style = PaintingStyle.fill,
    );

    // Subtle secondary AI glint at upper-right.
    final glintCenter = Offset(center.dx + unit * 0.24, center.dy - unit * 0.24);
    final glintPath = _fourPointStar(glintCenter, outer: unit * 0.065, inner: unit * 0.018);
    canvas.drawPath(
      glintPath,
      Paint()
        ..color = const Color(0xFFBAE6FD).withValues(alpha: 0.92)
        ..style = PaintingStyle.fill,
    );
  }

  void _drawArcPair(
    Canvas canvas, {
    required Offset center,
    required double radius,
    required double strokeWidth,
    required Color color,
  }) {
    final paint = Paint()
      ..color = color
      ..style = PaintingStyle.stroke
      ..strokeWidth = strokeWidth
      ..strokeCap = StrokeCap.round;

    const sweep = 0.42 * math.pi; // ~76 degrees per side
    final rect = Rect.fromCircle(center: center, radius: radius);
    // Right arc
    canvas.drawArc(rect, -sweep / 2, sweep, false, paint);
    // Left arc
    canvas.drawArc(rect, math.pi - sweep / 2, sweep, false, paint);
  }

  Path _fourPointStar(Offset c, {required double outer, required double inner}) {
    // Smooth concave 4-point AI sparkle via quadratic curves toward center.
    return Path()
      ..moveTo(c.dx, c.dy - outer)
      ..quadraticBezierTo(c.dx + inner * 0.35, c.dy - inner * 0.35, c.dx + outer, c.dy)
      ..quadraticBezierTo(c.dx + inner * 0.35, c.dy + inner * 0.35, c.dx, c.dy + outer)
      ..quadraticBezierTo(c.dx - inner * 0.35, c.dy + inner * 0.35, c.dx - outer, c.dy)
      ..quadraticBezierTo(c.dx - inner * 0.35, c.dy - inner * 0.35, c.dx, c.dy - outer)
      ..close();
  }

  @override
  bool shouldRepaint(covariant CustomPainter oldDelegate) => false;
}
