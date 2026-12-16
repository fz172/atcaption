/// Individual ATC transmission card (REQUIREMENTS §3.1, §3.2, P3.6).
library;

import 'package:flutter/material.dart';

import '../state/cockpit_controller.dart';
import '../theme/tokens.dart';
import 'transcribing_wave.dart';
import 'transcript_highlighter.dart';

class MessageCard extends StatelessWidget {
  const MessageCard({
    super.key,
    required this.item,
    required this.callsign,
    required this.fontSizePt,
    required this.isPaused,
    this.compact = false,
  });

  final TranscriptItem item;
  final String callsign;
  final int fontSizePt;
  final bool isPaused;
  final bool compact;

  @override
  Widget build(BuildContext context) {
    if (item.isWarning) {
      return _buildWarningCard();
    }

    final cleanCallsign = callsign.trim();
    final isAlert = item.isOwnship ||
        (cleanCallsign.isNotEmpty &&
            item.text.toUpperCase().contains(cleanCallsign.toUpperCase()));
    final isLoading = item.isStreaming && item.text.trim().isEmpty;
    final showStreaming = item.isStreaming && !isPaused;
    final highlightBorder = isLoading || showStreaming;

    return RepaintBoundary(
      child: Container(
        padding: EdgeInsets.symmetric(
          horizontal: compact ? 14 : 18,
          vertical: compact ? 10 : 14,
        ),
        decoration: BoxDecoration(
          color: isAlert ? CockpitTokens.cardAlert : CockpitTokens.card,
          borderRadius: BorderRadius.circular(12),
          border: Border.all(
            color: highlightBorder
                ? CockpitTokens.primaryAccent
                : isAlert
                    ? CockpitTokens.alertAccent.withValues(alpha: 0.6)
                    : CockpitTokens.cardBorder,
            width: highlightBorder ? 2.0 : 1.3,
          ),
        ),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                Text(
                  item.utcTime,
                  style: const TextStyle(
                    fontSize: 13,
                    fontWeight: FontWeight.w700,
                    fontFamily: CockpitTokens.monoFontFamily,
                    color: CockpitTokens.textMuted,
                  ),
                ),
                if (isAlert) ...[
                  const SizedBox(width: 10),
                  Container(
                    padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 2),
                    decoration: BoxDecoration(
                      color: CockpitTokens.alertAccent.withValues(alpha: 0.2),
                      borderRadius: BorderRadius.circular(4),
                    ),
                    child: Text(
                      cleanCallsign.isNotEmpty ? cleanCallsign : 'OWNSHIP',
                      style: const TextStyle(
                        fontSize: 12,
                        fontWeight: FontWeight.w900,
                        color: CockpitTokens.alertAccent,
                      ),
                    ),
                  ),
                ],
                const Spacer(),
                if (isLoading)
                  const Text(
                    'TRANSCRIBING',
                    style: TextStyle(
                      fontSize: 12,
                      fontWeight: FontWeight.w800,
                      letterSpacing: 0.9,
                      color: CockpitTokens.primaryAccent,
                    ),
                  )
                else if (showStreaming)
                  const Text(
                    'LIVE STREAM',
                    style: TextStyle(
                      fontSize: 12,
                      fontWeight: FontWeight.w800,
                      letterSpacing: 0.9,
                      color: CockpitTokens.primaryAccent,
                    ),
                  ),
              ],
            ),
            SizedBox(height: compact ? 4 : 6),
            if (isLoading)
              TranscribingWave(
                key: const Key('transcribing_wave'),
                height: (fontSizePt * 1.32).clamp(24.0, 46.0),
              )
            else
              RichText(
                text: TextSpan(
                  style: TextStyle(
                    fontSize: fontSizePt.toDouble(),
                    height: 1.32,
                    fontWeight: FontWeight.w500,
                    fontFamily: CockpitTokens.fontFamily,
                    color: CockpitTokens.textPrimary,
                  ),
                  children: buildRichTranscriptSpans(
                    item.text,
                    callsign: cleanCallsign,
                    primaryAccent: CockpitTokens.primaryAccent,
                    alertAccent: CockpitTokens.alertAccent,
                  ),
                ),
              ),
          ],
        ),
      ),
    );
  }

  Widget _buildWarningCard() {
    return RepaintBoundary(
      child: Container(
        padding: EdgeInsets.symmetric(
          horizontal: compact ? 14 : 18,
          vertical: compact ? 10 : 12,
        ),
        decoration: BoxDecoration(
          color: CockpitTokens.errorRed.withValues(alpha: 0.14),
          borderRadius: BorderRadius.circular(12),
          border: Border.all(
            color: CockpitTokens.errorRed.withValues(alpha: 0.75),
            width: 1.6,
          ),
        ),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                Text(
                  item.utcTime,
                  style: const TextStyle(
                    fontSize: 13,
                    fontWeight: FontWeight.w700,
                    fontFamily: CockpitTokens.monoFontFamily,
                    color: CockpitTokens.textMuted,
                  ),
                ),
                const SizedBox(width: 10),
                const Icon(
                  Icons.warning_amber_rounded,
                  size: 16,
                  color: CockpitTokens.errorRed,
                ),
                const SizedBox(width: 6),
                Container(
                  key: const Key('buffer_drop_badge'),
                  padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 2),
                  decoration: BoxDecoration(
                    color: CockpitTokens.errorRed.withValues(alpha: 0.2),
                    borderRadius: BorderRadius.circular(4),
                  ),
                  child: const Text(
                    'PROCESSING BLOCKED',
                    style: TextStyle(
                      fontSize: 11.5,
                      fontWeight: FontWeight.w900,
                      letterSpacing: 0.6,
                      color: CockpitTokens.errorRed,
                    ),
                  ),
                ),
              ],
            ),
            SizedBox(height: compact ? 4 : 6),
            Text(
              item.text,
              style: TextStyle(
                fontSize: (fontSizePt * 0.85).clamp(15.0, 24.0),
                height: 1.3,
                fontWeight: FontWeight.w700,
                fontFamily: CockpitTokens.fontFamily,
                color: CockpitTokens.textPrimary,
              ),
            ),
          ],
        ),
      ),
    );
  }
}
