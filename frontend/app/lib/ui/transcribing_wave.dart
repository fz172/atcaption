/// Animated audio-wave loading indicator for in-flight transcriptions.
library;

import 'dart:math' as math;

import 'package:flutter/material.dart';

import '../theme/tokens.dart';

class TranscribingWave extends StatefulWidget {
  const TranscribingWave({
    super.key,
    this.height = 32.0,
    this.color = CockpitTokens.primaryAccent,
    this.barCount = 24,
  });

  final double height;
  final Color color;
  final int barCount;

  @override
  State<TranscribingWave> createState() => _TranscribingWaveState();
}

class _TranscribingWaveState extends State<TranscribingWave>
    with SingleTickerProviderStateMixin {
  late final AnimationController _controller;

  @override
  void initState() {
    super.initState();
    _controller = AnimationController(
      vsync: this,
      duration: const Duration(milliseconds: 1200),
    )..repeat();
  }

  @override
  void dispose() {
    _controller.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final width = widget.barCount * 8.0;
    return Semantics(
      label: 'Transcribing radio transmission',
      child: Padding(
        padding: const EdgeInsets.symmetric(vertical: 4),
        child: SizedBox(
          width: width,
          height: widget.height,
          child: AnimatedBuilder(
            animation: _controller,
            builder: (context, _) {
              return CustomPaint(
                painter: _AudioWavePainter(
                  phase: _controller.value * 2 * math.pi,
                  color: widget.color,
                  barCount: widget.barCount,
                ),
              );
            },
          ),
        ),
      ),
    );
  }
}

class _AudioWavePainter extends CustomPainter {
  const _AudioWavePainter({
    required this.phase,
    required this.color,
    required this.barCount,
  });

  final double phase;
  final Color color;
  final int barCount;

  @override
  void paint(Canvas canvas, Size size) {
    if (barCount <= 0 || size.isEmpty) return;
    const barWidth = 3.5;
    const gap = 4.5;
    final step = barWidth + gap;
    final totalWidth = barCount * barWidth + (barCount - 1) * gap;
    final startX = math.max(0.0, (size.width - totalWidth) / 2);
    final midY = size.height / 2;
    final minBarHeight = math.max(4.0, size.height * 0.16);
    final maxBarHeight = math.max(minBarHeight, size.height * 0.92);

    final paint = Paint()..style = PaintingStyle.fill;

    for (var i = 0; i < barCount; i++) {
      final t = barCount > 1 ? i / (barCount - 1) : 0.5;
      final waveA = math.sin(phase + i * 0.55);
      final waveB = math.sin(phase * 2.0 - i * 0.35 + 1.1);
      final level = (0.5 + 0.32 * waveA + 0.18 * waveB).clamp(0.0, 1.0);
      final envelope = 0.35 + 0.65 * math.sin(t * math.pi);
      final barHeight = minBarHeight + (maxBarHeight - minBarHeight) * level * envelope;

      paint.color = color.withValues(alpha: (0.40 + 0.60 * level * envelope).clamp(0.0, 1.0));
      final x = startX + i * step;
      final rect = RRect.fromRectAndRadius(
        Rect.fromLTWH(x, midY - barHeight / 2, barWidth, barHeight),
        const Radius.circular(barWidth / 2),
      );
      canvas.drawRRect(rect, paint);
    }
  }

  @override
  bool shouldRepaint(covariant _AudioWavePainter oldDelegate) {
    return oldDelegate.phase != phase ||
        oldDelegate.color != color ||
        oldDelegate.barCount != barCount;
  }
}
