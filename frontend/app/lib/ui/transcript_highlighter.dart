/// Entity highlighting & UTC formatting for cockpit transcripts (REQUIREMENTS §3.2, P3.6).
///
/// Ports `_buildRichTranscriptText` from `frontend/ui/sample_code.dart`, adding
/// an explicit guard so an empty ownship callsign never produces a `(|...)`
/// zero-width regex match, plus spoken N-number callsign matching.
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
    r'Runway\s+\d+(?:[LRC]|\s+(?:Left|Right|Center))?|heading\s+\d{3}|squawk\s+[0-7]{4}\b|altimeter\s+\d{2}\.?\d{2}|\d{3}\.\d{1,3}|\d{1,2},\d{3}';

const Map<String, String> _natoWords = {
  'A': 'alph?a|alfa',
  'B': 'bravo',
  'C': 'charlie',
  'D': 'delta',
  'E': 'echo',
  'F': 'foxtrot',
  'G': 'golf',
  'H': 'hotel',
  'I': 'india',
  'J': 'juliett?',
  'K': 'kilo',
  'L': 'lima',
  'M': 'mike',
  'N': 'november',
  'O': 'oscar',
  'P': 'papa',
  'Q': 'quebec',
  'R': 'romeo',
  'S': 'sierra',
  'T': 'tango',
  'U': 'uniform',
  'V': 'victor',
  'W': 'whiskey',
  'X': 'x-?ray',
  'Y': 'yankee',
  'Z': 'zulu',
};

final RegExp _nNumberRe = RegExp(r'^N([0-9]{1,5})([A-Z]{0,2})$');

List<String> _ownshipAlternations(String cleanCallsign) {
  if (cleanCallsign.isEmpty) return const [];
  final alts = <String>[RegExp.escape(cleanCallsign)];
  final normalized = cleanCallsign.replaceAll(RegExp(r'\s+'), ' ').toUpperCase();
  final m = _nNumberRe.firstMatch(normalized);
  if (m != null) {
    final digits = m.group(1)!;
    final letters = m.group(2)!;
    final tokens = <String>[
      digits.split('').map(RegExp.escape).join(r'[\s,]*'),
      for (var i = 0; i < letters.length; i++)
        '(?:${_natoWords[letters[i]] ?? RegExp.escape(letters[i])})',
    ];
    final tailPat = tokens.join(r'[\s,]+');
    alts.add('november[\\s,]+$tailPat');
    if ((letters.isNotEmpty && digits.length + letters.length >= 3) ||
        digits.length >= 3) {
      alts.add(tailPat);
      alts.add(RegExp.escape('$digits$letters'));
    }
    if (letters.isNotEmpty && digits.length + letters.length > 3) {
      final keep = (3 - letters.length) < 1 ? 1 : (3 - letters.length);
      final abbrevDigits = digits.substring(digits.length - keep);
      alts.add(RegExp.escape('$abbrevDigits$letters'));
    }
  }
  return alts;
}

/// Build highlighted [TextSpan] children for one ATC transcript.
List<TextSpan> buildRichTranscriptSpans(
  String text, {
  required String callsign,
  required Color primaryAccent,
  required Color alertAccent,
}) {
  final cleanCallsign = callsign.trim();
  final ownshipAlts = _ownshipAlternations(cleanCallsign);
  final ownshipPatternStr = ownshipAlts.isNotEmpty
      ? '(?:${ownshipAlts.join('|')})'
      : null;

  final patternStr = ownshipPatternStr != null
      ? '(?:\\b$ownshipPatternStr\\b|$_aviationTokensPattern)'
      : '($_aviationTokensPattern)';
  final pattern = RegExp(patternStr, caseSensitive: false);
  final ownshipExact = ownshipPatternStr != null
      ? RegExp('^$ownshipPatternStr\$', caseSensitive: false)
      : null;

  final spans = <TextSpan>[];
  var cursor = 0;

  for (final match in pattern.allMatches(text)) {
    if (match.start > cursor) {
      spans.add(TextSpan(text: text.substring(cursor, match.start)));
    }
    final token = match.group(0)!;
    final isOwnTail = ownshipExact != null && ownshipExact.hasMatch(token);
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
