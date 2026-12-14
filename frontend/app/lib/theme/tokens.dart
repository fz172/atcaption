/// Visual design tokens for the ATCaption cockpit display (REQUIREMENTS §3.3).
///
/// Matches the dark-only palette and typography of `frontend/ui/sample_code.dart`.
library;

import 'package:flutter/material.dart';

abstract final class CockpitTokens {
  // Surfaces & borders
  static const Color bg = Color(0xFF0A0E17);
  static const Color surface = Color(0xFF131A26);
  static const Color card = Color(0xFF121824);
  static const Color cardAlert = Color(0xFF162133);
  static const Color controlBg = Color(0xFF1C2536);
  static const Color border = Color(0xFF263244);
  static const Color cardBorder = Color(0xFF222D3D);
  static const Color controlBorder = Color(0xFF334155);
  static const Color modalBorder = Color(0xFF283548);
  static const Color divider = Color(0xFF263142);

  // Accents & semantic colors (dark-only; NVG red mode out of scope per §4)
  static const Color primaryAccent = Color(0xFF38BDF8);
  static const Color alertAccent = Color(0xFFF59E0B);
  static const Color liveGreen = Color(0xFF10B981);
  static const Color errorRed = Color(0xFFEF4444);

  // Text
  static const Color textPrimary = Color(0xFFF8FAFC);
  static const Color textMuted = Color(0xFF94A3B8);

  // Typography
  static const String fontFamily = 'Roboto';
  static const String monoFontFamily = 'monospace';

  // Ranges & defaults (§4)
  static const int fontSizeMin = 18;
  static const int fontSizeMax = 34;
  static const int fontSizeDefault = 24;
  static const int fontSizeDivisions = 8;

  static const double radiusMinNm = 20.0;
  static const double radiusMaxNm = 100.0;
  static const double radiusDefaultNm = 50.0;
  static const int radiusDivisions = 16;

  // Touch & layout constants (§3.4, §3.5)
  static const double minTouchTarget = 48.0;
  static const double compactHeightThreshold = 500.0;
  static const double headerHeight = 68.0;
  static const double compactHeaderHeight = 54.0;
  static const double footerHeight = 84.0;
  static const double compactFooterHeight = 64.0;
}

ThemeData buildCockpitTheme() {
  return ThemeData(
    brightness: Brightness.dark,
    scaffoldBackgroundColor: CockpitTokens.bg,
    fontFamily: CockpitTokens.fontFamily,
    colorScheme: const ColorScheme.dark(
      primary: CockpitTokens.primaryAccent,
      secondary: CockpitTokens.alertAccent,
      surface: CockpitTokens.surface,
      error: CockpitTokens.errorRed,
    ),
    dividerColor: CockpitTokens.divider,
    snackBarTheme: const SnackBarThemeData(
      backgroundColor: CockpitTokens.controlBg,
      contentTextStyle: TextStyle(color: CockpitTokens.textPrimary),
    ),
  );
}
