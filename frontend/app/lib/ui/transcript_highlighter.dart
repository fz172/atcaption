/// Entity highlighting & UTC formatting for cockpit transcripts (REQUIREMENTS §3.2, P3.6).
///
/// Ports `_buildRichTranscriptText` from `frontend/ui/sample_code.dart`, adding
/// an explicit guard so an empty ownship callsign never produces a `(|...)`
/// zero-width regex match.
library;

import 'package:flutter/material.dart';

/// Format an ISO-8601 UTC timestamp (`2026-12-13T18:41:12Z`) as `HH:MM:SSZ`.
String formatUtcTime(String isoUtc) {
  final trimmed = isoUtc.trim();
  if (trimmed.isEmpty) return '--:--:--Z';
  final parsed = DateTime.tryParse(trimmed);
  if (parsed != null) {
    final u = parsed.toUtc();
    String two(int n) => n.toString().padLeft(2, '0');
    return '${two(u.hour)}:${two(u.minute)}:${two(u.second)}Z';
  }
  final tIdx = trimmed.indexOf('T');
  if (tIdx != -1 && trimmed.length >= tIdx + 9) {
    final rest = trimmed.substring(tIdx + 1);
    final timePart = rest.split('.').first;
    return timePart.endsWith('Z') ? timePart : '${timePart}Z';
  }
  return trimmed;
}

const String _aviationTokensPattern =
    r'Runway\s+\d+[LRC]?|heading\s+\d{3}|squawk\s+\d{4}|altimeter\s+\d{2}\.\d{2}|\d{3}\.\d{1,3}|\d{1,2},\d{3}';

/// Build highlighted [TextSpan] children for one ATC transcript.
List<TextSpan> buildRichTranscriptSpans(
  String text, {
  required String callsign,
  required Color primaryAccent,
  required Color alertAccent,
}) {
  final cleanCallsign = callsign.trim();
  final patternStr = cleanCallsign.isNotEmpty
      ? '(${RegExp.escape(cleanCallsign)}|$_aviationTokensPattern)'
      : '($_aviationTokensPattern)';
  final pattern = RegExp(patternStr, caseSensitive: false);

  final spans = <TextSpan>[];
  var cursor = 0;
  final upperCallsign = cleanCallsign.toUpperCase();

  for (final match in pattern.allMatches(text)) {
    if (match.start > cursor) {
      spans.add(TextSpan(text: text.substring(cursor, match.start)));
    }
    final token = match.group(0)!;
    final isOwnTail =
        upperCallsign.isNotEmpty && token.toUpperCase() == upperCallsign;
    spans.add(
      TextSpan(
        text: token,
        style: TextStyle(
          color: isOwnTail ? alertAccent : primaryAccent,
          fontWeight: FontWeight.w900,
        ),
      ),
    );
    cursor = match.end;
  }

  if (cursor < text.length) {
    spans.add(TextSpan(text: text.substring(cursor)));
  }

  return spans;
}
