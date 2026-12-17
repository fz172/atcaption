import 'package:flutter_test/flutter_test.dart';

import 'package:atcaption_ui/theme/tokens.dart';
import 'package:atcaption_ui/ui/transcript_highlighter.dart';

void main() {
  group('formatUtcTime', () {
    test('formats ISO-8601 UTC to HH:MM:SSZ', () {
      expect(formatUtcTime('2026-12-13T18:41:12Z'), '18:41:12Z');
      expect(formatUtcTime('2026-12-13T04:05:09.123Z'), '04:05:09Z');
    });

    test('handles empty input safely', () {
      expect(formatUtcTime(''), '--:--:--Z');
    });
  });

  group('buildRichTranscriptSpans', () {
    test('highlights ownship in amber and clearances in sky blue', () {
      const text =
          'Sling N532SL, Runway 32L, fly heading 210, squawk 4521, '
          'altimeter 30.12, contact 127.15, maintain 6,500.';

      final spans = buildRichTranscriptSpans(
        text,
        callsign: 'N532SL',
        primaryAccent: CockpitTokens.primaryAccent,
        alertAccent: CockpitTokens.alertAccent,
      );

      final styled = spans.where((s) => s.style != null).toList();
      final byText = {for (final s in styled) s.text!: s.style!.color};

      expect(byText['N532SL'], CockpitTokens.alertAccent);
      expect(byText['Runway 32L'], CockpitTokens.primaryAccent);
      expect(byText['heading 210'], CockpitTokens.primaryAccent);
      expect(byText['squawk 4521'], CockpitTokens.primaryAccent);
      expect(byText['altimeter 30.12'], CockpitTokens.primaryAccent);
      expect(byText['127.15'], CockpitTokens.primaryAccent);
      expect(byText['6,500'], CockpitTokens.primaryAccent);
      expect(spans.map((s) => s.text).join(), text);
    });

    test('handles empty callsign without zero-width match bug', () {
      const text = 'Skyhawk 412SP cleared Runway 32.';
      final spans = buildRichTranscriptSpans(
        text,
        callsign: '',
        primaryAccent: CockpitTokens.primaryAccent,
        alertAccent: CockpitTokens.alertAccent,
      );

      expect(spans.map((s) => s.text).join(), text);
      final highlighted = spans.where((s) => s.style != null).toList();
      expect(highlighted.length, 1);
      expect(highlighted.single.text, 'Runway 32');
      expect(highlighted.single.style?.color, CockpitTokens.primaryAccent);
    });

    test('highlights spoken N-number ownship, spoken runway suffix, and 4-digit altimeter', () {
      const text =
          'November 532 Sierra Lima and 532 Sierra Lima, Runway 14 Left, altimeter 3029.';
      final spans = buildRichTranscriptSpans(
        text,
        callsign: 'N532SL',
        primaryAccent: CockpitTokens.primaryAccent,
        alertAccent: CockpitTokens.alertAccent,
      );

      final styled = spans.where((s) => s.style != null).toList();
      final byText = {for (final s in styled) s.text!: s.style!.color};

      expect(byText['November 532 Sierra Lima'], CockpitTokens.alertAccent);
      expect(byText['532 Sierra Lima'], CockpitTokens.alertAccent);
      expect(byText['Runway 14 Left'], CockpitTokens.primaryAccent);
      expect(byText['altimeter 3029'], CockpitTokens.primaryAccent);
      expect(spans.map((s) => s.text).join(), text);
    });

    test('highlights compacted ownship N-number, abbreviated tail, and FAA suffix', () {
      const text = 'Experimental 532SL and 2SL, N532SL cleared to land Runway 32.';
      final spans = buildRichTranscriptSpans(
        text,
        callsign: 'N532SL',
        primaryAccent: CockpitTokens.primaryAccent,
        alertAccent: CockpitTokens.alertAccent,
      );

      final styled = spans.where((s) => s.style != null).toList();
      final byText = {for (final s in styled) s.text!: s.style!.color};

      expect(byText['532SL'], CockpitTokens.alertAccent);
      expect(byText['2SL'], CockpitTokens.alertAccent);
      expect(byText['N532SL'], CockpitTokens.alertAccent);
      expect(byText['Runway 32'], CockpitTokens.primaryAccent);
      expect(spans.map((s) => s.text).join(), text);
    });

    test('highlights octal squawks and 3-digit headings, skips impossible non-octal squawk 5182', () {
      const text = 'Fly heading 060, squawk 0430, not squawk 5182.';
      final spans = buildRichTranscriptSpans(
        text,
        callsign: '',
        primaryAccent: CockpitTokens.primaryAccent,
        alertAccent: CockpitTokens.alertAccent,
      );

      final styled = spans.where((s) => s.style != null).toList();
      final byText = {for (final s in styled) s.text!: s.style!.color};

      expect(byText['heading 060'], CockpitTokens.primaryAccent);
      expect(byText['squawk 0430'], CockpitTokens.primaryAccent);
      expect(byText.containsKey('squawk 5182'), isFalse);
      expect(spans.map((s) => s.text).join(), text);
    });
  });
}
