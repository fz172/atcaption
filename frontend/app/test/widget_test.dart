import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';

import 'package:atcaption_ui/ipc/mock_backend.dart';
import 'package:atcaption_ui/main.dart';

void main() {
  testWidgets('ATCaptionApp boots with MockBackend in landscape', (tester) async {
    tester.view.physicalSize = const Size(1280, 800);
    tester.view.devicePixelRatio = 1.0;
    addTearDown(tester.view.reset);

    final mock = MockBackend(tickInterval: const Duration(minutes: 5));
    await tester.pumpWidget(ATCaptionApp(backend: mock));
    await tester.pumpAndSettle();

    expect(find.text('ATCaption'), findsOneWidget);
    expect(find.byKey(const Key('rx_badge')), findsNothing);
    expect(find.text('PAUSE TRANSCRIPTION'), findsOneWidget);
  });
}
