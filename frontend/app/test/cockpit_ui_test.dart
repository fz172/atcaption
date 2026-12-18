import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';

import 'package:atcaption_ui/ipc/client.dart';
import 'package:atcaption_ui/ipc/contract.dart';
import 'package:atcaption_ui/main.dart';
import 'package:atcaption_ui/theme/tokens.dart';

/// Fixture hotword stack for UI tests (§8 layers 1–4, small but realistic).
const HotwordSnapshot testHotwords = HotwordSnapshot(
  version: 2,
  boost: 2.0,
  overlayId: 'test0verl0ad',
  staticAtc: <String>['roger', 'wilco'],
  staticAirlines: <String>['Cessna 172'],
  overlay: <String>['Palo Alto Airport'],
  callsign: 'N532SL',
);

class FakeBackend implements AtcaptionBackend {
  FakeBackend({
    this.initialMessages = const [],
    this.initialSettings,
    this.initialVersion = 'abc1234+model-v9',
    this.initialRx = 'listening',
    this.rejectIdents = const {'KXYZ', 'BAD'},
  });

  final List<Map<String, dynamic>> initialMessages;
  final Map<String, dynamic>? initialSettings;
  final String initialVersion;
  final String initialRx;
  final Set<String> rejectIdents;

  final StreamController<Event> _events = StreamController<Event>.broadcast();
  final StreamController<ConnectionUpdate> _connection =
      StreamController<ConnectionUpdate>.broadcast();

  ConnectionUpdate _conn = const ConnectionUpdate(ConnectionStatus.connected, '/tmp/test.sock');
  final List<Command> sentCommands = <Command>[];

  late Map<String, dynamic> settingsState = {
    'location': 'KPAO',
    'location_name': 'Palo Alto Airport',
    'location_source': 'manual',
    'gps_available': false,
    'radius_nm': 50.0,
    'callsign': 'N532SL',
    'squelch': 0.02,
    'logging': true,
    'audio_device': 'plughw:2,0',
    'font_size_pt': 24,
    ...?initialSettings,
  };
  late String rxState = initialRx;
  late String version = initialVersion;
  late List<Map<String, dynamic>> messages = List<Map<String, dynamic>>.from(initialMessages);

  @override
  Stream<Event> get events => _events.stream;

  @override
  Stream<ConnectionUpdate> get connection => _connection.stream;

  @override
  ConnectionUpdate get currentConnection => _conn;

  @override
  String get endpointLabel => '/tmp/test.sock';

  void emitEvent(Event event) => _events.add(event);

  void emitConnection(ConnectionUpdate update) {
    _conn = update;
    _connection.add(update);
  }

  @override
  Future<void> start() async {
    _connection.add(_conn);
    _events.add(
      StateSnapshot(
        rx: rxState,
        version: version,
        settings: Map<String, dynamic>.from(settingsState),
        messages: List<Map<String, dynamic>>.from(messages),
        hotwords: testHotwords,
      ),
    );
  }

  @override
  Future<bool> send(Command command) async {
    sentCommands.add(command);
    if (!_conn.isConnected) return false;
    switch (command) {
      case GetState():
        _events.add(
          StateSnapshot(
            rx: rxState,
            version: version,
            settings: Map<String, dynamic>.from(settingsState),
            messages: List<Map<String, dynamic>>.from(messages),
            hotwords: testHotwords,
          ),
        );
      case Pause():
        rxState = 'paused';
        _events.add(Status(state: 'paused', detail: ''));
        _events.add(Ack(cmd: 'pause', ok: true));
      case Resume():
        rxState = 'listening';
        _events.add(Status(state: 'listening', detail: 'alsa: hw:2,0'));
        _events.add(Ack(cmd: 'resume', ok: true));
      case SetFontSize(:final pt):
        settingsState['font_size_pt'] = pt.clamp(18, 34);
        _events.add(Ack(cmd: 'set_font_size', ok: true));
      case SetHotwordRadius(:final nm):
        settingsState['radius_nm'] = nm.clamp(20.0, 100.0);
        _events.add(Ack(cmd: 'set_hotword_radius', ok: true));
      case SetSquelch(:final threshold):
        settingsState['squelch'] = threshold;
        _events.add(Ack(cmd: 'set_squelch', ok: true));
      case SetLogging(:final enabled):
        settingsState['logging'] = enabled;
        _events.add(Diagnostics(level: 'info', msg: 'logging=$enabled'));
        _events.add(Ack(cmd: 'set_logging', ok: true));
      case SetCallsign(:final tail):
        settingsState['callsign'] = tail.trim().toUpperCase();
        _events.add(Ack(cmd: 'set_callsign', ok: true));
      case SetLocation(:final ident):
        final code = (ident ?? '').trim().toUpperCase();
        if (rejectIdents.contains(code)) {
          _events.add(
            Ack(
              cmd: 'set_location',
              ok: false,
              error: "airport ident '$code' not found in index",
            ),
          );
        } else {
          final canonical = code == 'E16' ? 'KE16' : code;
          final name = switch (canonical) {
            'KE16' => 'San Martin Airport',
            'KSFO' => 'San Francisco International Airport',
            'KPAO' => 'Palo Alto Airport',
            _ => '$canonical Airport',
          };
          settingsState['location'] = canonical;
          settingsState['location_name'] = name;
          settingsState['location_source'] = 'manual';
          _events.add(Diagnostics(level: 'info', msg: 'overlay rebuilt for $canonical'));
          _events.add(Ack(cmd: 'set_location', ok: true));
        }
    }
    return true;
  }

  @override
  Future<void> dispose() async {
    await _events.close();
    await _connection.close();
  }
}

void main() {
  group('Responsive landscape layout & touch targets (P3.4, P3.7)', () {
    final viewports = <({String name, Size physical, double dpr})>[
      (name: '7-inch 1280x800 @ 1.0', physical: const Size(1280, 800), dpr: 1.0),
      (name: '7-inch 1280x800 @ 2.24', physical: const Size(1280, 800), dpr: 2.24),
      (name: '5-inch 800x480 @ 1.0', physical: const Size(800, 480), dpr: 1.0),
      (name: '5-inch 800x480 @ 1.5', physical: const Size(800, 480), dpr: 1.5),
    ];

    for (final vp in viewports) {
      testWidgets('renders cleanly with >=48px targets on ${vp.name}', (tester) async {
        tester.view.physicalSize = vp.physical;
        tester.view.devicePixelRatio = vp.dpr;
        addTearDown(tester.view.reset);

        final backend = FakeBackend(
          initialSettings: {'logging': true},
          initialMessages: [
            {
              'id': 'msg1',
              'utc_start': '2026-12-13T18:41:12Z',
              'text': 'N532SL, Runway 32L, heading 210, squawk 4521, altimeter 30.12.',
              'is_ownship': true,
              'latency_ms': 140,
            },
          ],
        );

        await tester.pumpWidget(ATCaptionApp(backend: backend));
        await tester.pumpAndSettle();

        expect(tester.takeException(), isNull);
        expect(find.byKey(const Key('app_logo_icon')), findsOneWidget);
        expect(find.byKey(const Key('rx_badge')), findsNothing);
        expect(find.byKey(const Key('recording_indicator')), findsNothing);
        expect(find.textContaining('COM1 MONITOR'), findsNothing);

        for (final key in const [
          Key('settings_button'),
          Key('pause_button'),
          Key('latest_button'),
        ]) {
          final size = tester.getSize(find.byKey(key));
          expect(size.width, greaterThanOrEqualTo(CockpitTokens.minTouchTarget));
          expect(size.height, greaterThanOrEqualTo(CockpitTokens.minTouchTarget));
        }

        // Open Settings and verify both tabs + QWERTY dialog fit without overflow.
        await tester.tap(find.byKey(const Key('settings_button')));
        await tester.pumpAndSettle();
        expect(tester.takeException(), isNull);
        expect(find.byKey(const Key('tab_cockpit')), findsOneWidget);
        expect(find.byKey(const Key('tab_diagnostics')), findsOneWidget);

        await tester.ensureVisible(find.byKey(const Key('location_setting_row')));
        await tester.tap(find.byKey(const Key('location_setting_row')));
        await tester.pumpAndSettle();
        expect(tester.takeException(), isNull);
        expect(find.byKey(const Key('qwerty_apply')), findsOneWidget);
      });
    }
  });

  group('Transcript feed, partials, cap & pause (P3.4, P3.5)', () {
    testWidgets('partial updates in place with LIVE STREAM then finalizes', (tester) async {
      tester.view.physicalSize = const Size(1280, 800);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.reset);

      final backend = FakeBackend();
      await tester.pumpWidget(ATCaptionApp(backend: backend));
      await tester.pumpAndSettle();

      backend.emitEvent(
        TranscriptPartial(
          id: 'u1',
          utcStart: '2026-12-13T18:42:00Z',
          text: 'Cessna 123AB, runway',
          isOwnship: false,
        ),
      );
      await tester.pumpAndSettle();
      expect(find.text('LIVE STREAM'), findsOneWidget);

      backend.emitEvent(
        TranscriptFinal(
          id: 'u1',
          utcStart: '2026-12-13T18:42:00Z',
          text: 'Cessna 123AB, Runway 32L cleared to land.',
          isOwnship: false,
          latencyMs: 220,
        ),
      );
      await tester.pumpAndSettle();
      expect(find.text('LIVE STREAM'), findsNothing);
      expect(find.textContaining('Runway 32L', findRichText: true), findsOneWidget);
    });

    testWidgets('empty partial renders animated wave loading card then replaces with final',
        (tester) async {
      tester.view.physicalSize = const Size(1280, 800);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.reset);

      final backend = FakeBackend();
      await tester.pumpWidget(ATCaptionApp(backend: backend));
      await tester.pumpAndSettle();

      backend.emitEvent(
        TranscriptPartial(
          id: 'u-wave',
          utcStart: '2026-12-13T18:42:05Z',
          text: '',
          isOwnship: false,
        ),
      );
      await tester.pump();
      await tester.pump();
      expect(find.byKey(const Key('transcribing_wave')), findsOneWidget);
      expect(find.text('TRANSCRIBING'), findsOneWidget);
      expect(find.text('LIVE STREAM'), findsNothing);

      // Advance the looping wave animation a few frames without errors.
      await tester.pump(const Duration(milliseconds: 200));
      await tester.pump(const Duration(milliseconds: 200));
      expect(find.byKey(const Key('transcribing_wave')), findsOneWidget);
      expect(tester.takeException(), isNull);

      backend.emitEvent(
        TranscriptFinal(
          id: 'u-wave',
          utcStart: '2026-12-13T18:42:05Z',
          text: 'N532SL, cleared to land Runway 32L.',
          isOwnship: true,
          latencyMs: 1850,
        ),
      );
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('transcribing_wave')), findsNothing);
      expect(find.text('TRANSCRIBING'), findsNothing);
      expect(find.textContaining('cleared to land', findRichText: true), findsOneWidget);
      expect(find.byKey(const ValueKey<String>('u-wave')), findsOneWidget);
    });

    testWidgets('status transcribing fallback shows wave card and clears or replaces cleanly',
        (tester) async {
      tester.view.physicalSize = const Size(1280, 800);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.reset);

      final backend = FakeBackend();
      await tester.pumpWidget(ATCaptionApp(backend: backend));
      await tester.pumpAndSettle();

      backend.emitEvent(Status(state: 'transcribing', detail: 'gate open'));
      await tester.pump();
      await tester.pump();
      expect(find.byKey(const Key('transcribing_wave')), findsOneWidget);
      expect(find.text('TRANSCRIBING'), findsOneWidget);

      // Listening state clears an unused loading placeholder.
      backend.emitEvent(Status(state: 'listening', detail: 'ready'));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('transcribing_wave')), findsNothing);

      // Final replaces fallback in place when no partial arrived first.
      backend.emitEvent(Status(state: 'transcribing', detail: 'gate open'));
      await tester.pump();
      await tester.pump();
      expect(find.byKey(const Key('transcribing_wave')), findsOneWidget);

      backend.emitEvent(
        TranscriptFinal(
          id: 'u-fallback',
          utcStart: '2026-12-13T18:43:00Z',
          text: 'Tower, Skyhawk 42 ready for departure.',
        ),
      );
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('transcribing_wave')), findsNothing);
      expect(find.textContaining('Skyhawk 42', findRichText: true), findsOneWidget);
      expect(find.byKey(const Key('transcript_feed')), findsOneWidget);
      expect(
        find.descendant(
          of: find.byKey(const Key('transcript_feed')),
          matching: find.textContaining('Skyhawk 42', findRichText: true),
        ),
        findsOneWidget,
      );
    });

    testWidgets('caps feed at 200 messages and pause toggles RX badge', (tester) async {
      tester.view.physicalSize = const Size(1280, 800);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.reset);

      final backend = FakeBackend();
      await tester.pumpWidget(ATCaptionApp(backend: backend));
      await tester.pumpAndSettle();

      for (var i = 0; i < 205; i++) {
        backend.emitEvent(
          TranscriptFinal(
            id: 'm$i',
            utcStart: '2026-12-13T18:40:00Z',
            text: 'Transmission number $i',
          ),
        );
      }
      await tester.pumpAndSettle();

      // Oldest 5 evicted; jump to top to verify m0 is gone and m5 exists.
      final scrollable = tester.state<ScrollableState>(
        find.descendant(
          of: find.byKey(const Key('transcript_feed')),
          matching: find.byType(Scrollable),
        ),
      );
      scrollable.position.jumpTo(0);
      await tester.pump();
      expect(find.textContaining('Transmission number 0', findRichText: true), findsNothing);
      expect(find.textContaining('Transmission number 5', findRichText: true), findsOneWidget);

      // Latest button scrolls back to bottom.
      await tester.tap(find.byKey(const Key('latest_button')));
      await tester.pumpAndSettle();
      expect(find.textContaining('Transmission number 204', findRichText: true), findsOneWidget);

      // Pause / resume round-trip.
      await tester.tap(find.byKey(const Key('pause_button')));
      await tester.pumpAndSettle();
      expect(find.text('UNPAUSE TRANSCRIPTION'), findsOneWidget);

      await tester.tap(find.byKey(const Key('pause_button')));
      await tester.pumpAndSettle();
      expect(find.text('PAUSE TRANSCRIPTION'), findsOneWidget);
    });
  });

  group('Settings sheet, QWERTY keyboard & Diagnostics tab (P3.8–P3.10)', () {
    testWidgets('edits settings via IPC, rejects bad ICAO inline, shows Diagnostics',
        (tester) async {
      tester.view.physicalSize = const Size(1280, 800);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.reset);

      final backend = FakeBackend();
      await tester.pumpWidget(ATCaptionApp(backend: backend));
      await tester.pumpAndSettle();

      await tester.tap(find.byKey(const Key('settings_button')));
      await tester.pumpAndSettle();

      // 1. Font size slider sends SetFontSize on release.
      final fontSlider = find.byKey(const Key('font_size_slider'));
      await tester.drag(fontSlider, const Offset(120, 0));
      await tester.pumpAndSettle();
      expect(backend.sentCommands.whereType<SetFontSize>().isNotEmpty, isTrue);

      // 1b. Callsign QWERTY edit sends SetCallsign.
      await tester.ensureVisible(find.byKey(const Key('callsign_setting_row')));
      await tester.tap(find.byKey(const Key('callsign_setting_row')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('qwerty_clear')));
      await tester.pump();
      for (final ch in ['N', '1', '2', '3', 'A', 'B']) {
        await tester.tap(find.text(ch).last);
      }
      await tester.tap(find.byKey(const Key('qwerty_apply')));
      await tester.pumpAndSettle();
      expect(backend.settingsState['callsign'], 'N123AB');

      // 2. Location shows GPS UNAVAILABLE + full name hint; manual QWERTY rejects KXYZ, accepts FAA E16.
      expect(find.byKey(const Key('gps_status_badge')), findsOneWidget);
      expect(find.text('GPS UNAVAILABLE'), findsOneWidget);
      expect(find.text('Manual Airport Code'), findsOneWidget);
      expect(find.text('Palo Alto Airport'), findsOneWidget);
      await tester.ensureVisible(find.byKey(const Key('location_setting_row')));
      await tester.tap(find.byKey(const Key('location_setting_row')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('qwerty_clear')));
      await tester.pump();
      for (final ch in ['K', 'X', 'Y', 'Z']) {
        await tester.tap(find.text(ch).last);
      }
      await tester.tap(find.byKey(const Key('qwerty_apply')));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('qwerty_error')), findsOneWidget);
      expect(find.textContaining('KXYZ'), findsWidgets);

      await tester.tap(find.byKey(const Key('qwerty_clear')));
      await tester.pump();
      for (final ch in ['E', '1', '6']) {
        await tester.tap(find.text(ch).last);
      }
      await tester.tap(find.byKey(const Key('qwerty_apply')));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('qwerty_apply')), findsNothing);
      expect(backend.settingsState['location'], 'KE16');
      expect(find.text('San Martin Airport'), findsOneWidget);

      // 2b. Radius slider shows explanatory subtitle and inline NM readout on same line as slider.
      await tester.ensureVisible(find.byKey(const Key('radius_slider')));
      expect(find.byKey(const Key('radius_subtitle')), findsOneWidget);
      expect(find.text('50 NM'), findsOneWidget);
      final sliderCenterY = tester.getCenter(find.byKey(const Key('radius_slider'))).dy;
      final valueCenterY = tester.getCenter(find.byKey(const Key('radius_value'))).dy;
      expect((sliderCenterY - valueCenterY).abs(), lessThan(4.0));
      await tester.drag(find.byKey(const Key('radius_slider')), const Offset(100, 0));
      await tester.pumpAndSettle();
      expect(backend.sentCommands.whereType<SetHotwordRadius>().isNotEmpty, isTrue);

      await tester.ensureVisible(find.byKey(const Key('squelch_slider')));
      await tester.drag(find.byKey(const Key('squelch_slider')), const Offset(100, 0));
      await tester.pumpAndSettle();
      expect(backend.sentCommands.whereType<SetSquelch>().isNotEmpty, isTrue);

      // 3. Logging defaults ON; toggling sends SetLogging(false) and overlays feedback without shifting layout.
      final scrollTopBefore = tester.getTopLeft(find.byKey(const Key('settings_scroll_view'))).dy;
      await tester.ensureVisible(find.byKey(const Key('logging_switch')));
      await tester.tap(find.byKey(const Key('logging_switch')));
      await tester.pumpAndSettle();
      expect(backend.settingsState['logging'], isFalse);
      expect(find.byKey(const Key('recording_indicator')), findsNothing);
      expect(find.byKey(const Key('settings_feedback_banner')), findsOneWidget);
      expect(
        tester.getTopLeft(find.byKey(const Key('settings_scroll_view'))).dy,
        scrollTopBefore,
      );
      await tester.pump(const Duration(seconds: 4));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('settings_feedback_banner')), findsNothing);
      expect(
        tester.getTopLeft(find.byKey(const Key('settings_scroll_view'))).dy,
        scrollTopBefore,
      );

      // 4. Diagnostics tab shows version, location source, audio device, and events.
      await tester.tap(find.byKey(const Key('tab_diagnostics')));
      await tester.pumpAndSettle();
      expect(find.text('abc1234+model-v9'), findsOneWidget);
      expect(find.text('MANUAL'), findsOneWidget);
      expect(find.text('plughw:2,0'), findsOneWidget);
      expect(find.textContaining('overlay rebuilt for KE16'), findsOneWidget);
    });

    testWidgets('disconnect & error banner recovers via get_state', (tester) async {
      tester.view.physicalSize = const Size(1280, 800);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.reset);

      final backend = FakeBackend();
      await tester.pumpWidget(ATCaptionApp(backend: backend));
      await tester.pumpAndSettle();

      // Simulate daemon crash / reconnect banner.
      backend.emitConnection(const ConnectionUpdate(ConnectionStatus.reconnecting, 'eof'));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('recovery_banner')), findsOneWidget);
      expect(find.textContaining('reconnecting'), findsOneWidget);

      // Tapping DIAGNOSTICS on banner opens Settings directly to Diagnostics tab.
      await tester.tap(find.byKey(const Key('banner_diagnostics_button')));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('diag_version')), findsOneWidget);
      await tester.tap(find.byKey(const Key('settings_close_button')));
      await tester.pumpAndSettle();

      // Reconnect + state restore clears banner and restores buffer.
      backend.emitConnection(const ConnectionUpdate(ConnectionStatus.connected, '/tmp/test.sock'));
      backend.emitEvent(
        StateSnapshot(
          rx: 'listening',
          version: 'abc1234+model-v9',
          settings: backend.settingsState,
          messages: [
            {
              'id': 'restored1',
              'utc_start': '2026-12-13T19:00:00Z',
              'text': 'Restored call after daemon restart.',
              'is_ownship': false,
            },
          ],
        ),
      );
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('recovery_banner')), findsNothing);
      expect(find.textContaining('Restored call after daemon restart.', findRichText: true), findsOneWidget);
    });

    testWidgets('hides manual location input when GPS is available and shows it when unavailable',
        (tester) async {
      tester.view.physicalSize = const Size(1280, 800);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.reset);

      final backend = FakeBackend(
        initialSettings: {
          'location': 'KPAO',
          'location_source': 'gps',
          'gps_available': true,
          'gps_lat': 37.4611,
          'gps_lon': -122.115,
        },
      );
      await tester.pumpWidget(ATCaptionApp(backend: backend));
      await tester.pumpAndSettle();

      await tester.tap(find.byKey(const Key('settings_button')));
      await tester.pumpAndSettle();

      expect(find.byKey(const Key('gps_status_badge')), findsOneWidget);
      expect(find.text('GPS AVAILABLE'), findsOneWidget);
      expect(find.textContaining('37.4611, -122.1150'), findsOneWidget);
      expect(find.byKey(const Key('location_setting_row')), findsNothing);

      // Simulate GPS fix lost → manual ICAO control appears.
      backend.settingsState['gps_available'] = false;
      backend.settingsState['location_source'] = 'manual';
      backend.settingsState.remove('gps_lat');
      backend.settingsState.remove('gps_lon');
      backend.emitEvent(
        StateSnapshot(
          rx: 'listening',
          version: backend.version,
          settings: Map<String, dynamic>.from(backend.settingsState),
          messages: const [],
        ),
      );
      await tester.pumpAndSettle();

      expect(find.text('GPS UNAVAILABLE'), findsOneWidget);
      expect(find.byKey(const Key('location_setting_row')), findsOneWidget);
    });

    testWidgets('Diagnostics lists the hotword stack split static vs dynamic',
        (tester) async {
      tester.view.physicalSize = const Size(1280, 800);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.reset);

      final backend = FakeBackend(
        initialSettings: {
          'location': 'KPAO',
          'location_source': 'gps',
          'gps_available': true,
          'gps_lat': 37.4619,
          'gps_lon': -122.1062,
        },
      );
      await tester.pumpWidget(ATCaptionApp(backend: backend));
      await tester.pumpAndSettle();

      await tester.tap(find.byKey(const Key('settings_button')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('tab_diagnostics')));
      await tester.pumpAndSettle();

      // Stack identity line + dynamic group expanded by default.
      expect(find.textContaining('Stack v2'), findsOneWidget);
      expect(find.text('DYNAMIC — 2 phrases in use'), findsOneWidget);
      expect(
        find.descendant(
          of: find.byKey(const Key('hotwords_dynamic_chips')),
          matching: find.text('Palo Alto Airport'),
        ),
        findsOneWidget,
      );
      expect(
        find.descendant(
          of: find.byKey(const Key('hotwords_dynamic_chips')),
          matching: find.text('N532SL'),
        ),
        findsOneWidget,
        reason: 'ownship callsign rides the dynamic group',
      );

      // Static group collapsed by default; SHOW reveals both file layers.
      expect(find.text('STATIC — 3 phrases loaded'), findsOneWidget);
      expect(find.text('roger'), findsNothing);
      final toggle = find.byKey(const Key('hotwords_static_toggle'));
      await tester.ensureVisible(toggle);
      await tester.pumpAndSettle();
      await tester.tap(toggle);
      await tester.pumpAndSettle();
      expect(find.text('ATC phraseology (2)'), findsOneWidget);
      expect(find.text('Aircraft & airlines (1)'), findsOneWidget);
      expect(find.text('roger'), findsOneWidget);
      expect(find.text('Cessna 172'), findsOneWidget);
      // HIDE collapses again.
      await tester.ensureVisible(toggle);
      await tester.pumpAndSettle();
      await tester.tap(toggle);
      await tester.pumpAndSettle();
      expect(find.text('roger'), findsNothing);
    });

    testWidgets('live State push updates GDL 90 Diagnostics and GPS availability while Settings is open',
        (tester) async {
      tester.view.physicalSize = const Size(1280, 800);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.reset);

      final backend = FakeBackend(
        initialSettings: {
          'location': 'E16',
          'location_source': 'gps',
          'gps_available': true,
          'gps_lat': 37.0817,
          'gps_lon': -121.5969,
        },
      );
      await tester.pumpWidget(ATCaptionApp(backend: backend));
      await tester.pumpAndSettle();

      final initialGetStates = backend.sentCommands.whereType<GetState>().length;
      await tester.tap(find.byKey(const Key('settings_button')));
      await tester.pumpAndSettle();
      // Opening Settings triggers a fresh get_state pull.
      expect(backend.sentCommands.whereType<GetState>().length, greaterThan(initialGetStates));

      // Live push: GDL 90 OK with 3 nearby aircraft.
      backend.emitEvent(
        StateSnapshot(
          rx: 'listening',
          version: backend.version,
          settings: Map<String, dynamic>.from(backend.settingsState),
          messages: const [],
          gdl90Available: true,
          gdl90TrafficCount: 3,
        ),
      );
      await tester.pumpAndSettle();
      expect(find.text('GPS AVAILABLE'), findsOneWidget);

      await tester.tap(find.byKey(const Key('tab_diagnostics')));
      await tester.pumpAndSettle();
      expect(find.byKey(const Key('diag_gdl90_status')), findsOneWidget);
      expect(find.text('ONLINE (3 nearby)'), findsOneWidget);

      // Simulate GDL 90 UDP silence → live pushed State flips Diagnostics to
      // NO SIGNAL and Cockpit GPS status to GPS UNAVAILABLE + Manual Airport Code.
      backend.settingsState['gps_available'] = false;
      backend.settingsState['location_source'] = 'manual';
      backend.settingsState.remove('gps_lat');
      backend.settingsState.remove('gps_lon');
      backend.emitEvent(
        StateSnapshot(
          rx: 'listening',
          version: backend.version,
          settings: Map<String, dynamic>.from(backend.settingsState),
          messages: const [],
          gdl90Available: false,
          gdl90TrafficCount: 0,
        ),
      );
      await tester.pumpAndSettle();
      expect(find.text('NO SIGNAL'), findsOneWidget);

      await tester.tap(find.byKey(const Key('tab_cockpit')));
      await tester.pumpAndSettle();
      expect(find.text('GPS UNAVAILABLE'), findsOneWidget);
      expect(find.byKey(const Key('location_setting_row')), findsOneWidget);

      // Valid GDL 90 packets resume → live pushed State recovers without closing Settings.
      backend.settingsState['gps_available'] = true;
      backend.settingsState['location_source'] = 'gps';
      backend.emitEvent(
        StateSnapshot(
          rx: 'listening',
          version: backend.version,
          settings: Map<String, dynamic>.from(backend.settingsState),
          messages: const [],
          gdl90Available: true,
          gdl90TrafficCount: 2,
        ),
      );
      await tester.pumpAndSettle();
      expect(find.text('GPS AVAILABLE'), findsOneWidget);
      expect(find.byKey(const Key('location_setting_row')), findsNothing);
    });
  });

  group('Dropped-utterance warning cards', () {
    testWidgets('does not render top buffer progress bar even when buffer is full',
        (tester) async {
      tester.view.physicalSize = const Size(1280, 800);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.reset);

      final backend = FakeBackend();
      await tester.pumpWidget(ATCaptionApp(backend: backend));
      await tester.pumpAndSettle();

      expect(find.byKey(const Key('daemon_buffer_bar')), findsNothing);

      backend.emitEvent(
        Status(
          state: 'transcribing',
          queueDepth: 8,
          queueCapacity: 8,
          queueDropped: 0,
        ),
      );
      await tester.pump();
      await tester.pump();

      expect(find.byKey(const Key('daemon_buffer_bar')), findsNothing);
    });

    testWidgets('inserts and coalesces warning cards when buffer overflows and drops utterances',
        (tester) async {
      tester.view.physicalSize = const Size(1280, 800);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.reset);

      final backend = FakeBackend(
        initialMessages: [
          {
            'id': 'm1',
            'utc_start': '2026-12-13T18:40:00Z',
            'text': 'San Martin traffic, downwind 14.',
            'is_ownship': false,
            'latency_ms': 180,
          },
        ],
      );
      await tester.pumpWidget(ATCaptionApp(backend: backend));
      await tester.pumpAndSettle();

      // Drop 1 utterance → 1 warning card appears.
      backend.emitEvent(
        Status(
          state: 'transcribing',
          queueDepth: 8,
          queueCapacity: 8,
          queueDropped: 1,
        ),
      );
      await tester.pump();
      await tester.pump();

      expect(find.byKey(const Key('buffer_drop_badge')), findsOneWidget);
      expect(find.text('PROCESSING BLOCKED'), findsOneWidget);
      expect(
        find.text('Processing blocked — daemon buffer full, 1 utterance dropped.'),
        findsOneWidget,
      );

      // Consecutive drops coalesce into the same warning card (now 4).
      backend.emitEvent(
        Status(
          state: 'transcribing',
          queueDepth: 8,
          queueCapacity: 8,
          queueDropped: 4,
        ),
      );
      await tester.pump();
      await tester.pump();

      expect(find.byKey(const Key('buffer_drop_badge')), findsOneWidget);
      expect(
        find.text('Processing blocked — daemon buffer full, 4 utterances dropped.'),
        findsOneWidget,
      );

      // A transcript arrives, then another drop → a second warning card is created.
      backend.emitEvent(
        TranscriptFinal(
          id: 'm2',
          utcStart: '2026-12-13T18:41:00Z',
          text: 'Cessna 123AB cleared to land.',
        ),
      );
      backend.emitEvent(
        Status(
          state: 'transcribing',
          queueDepth: 8,
          queueCapacity: 8,
          queueDropped: 6,
        ),
      );
      await tester.pump();
      await tester.pump();

      expect(find.byKey(const Key('buffer_drop_badge')), findsNWidgets(2));
      expect(
        find.text('Processing blocked — daemon buffer full, 2 utterances dropped.'),
        findsOneWidget,
      );
    });

    testWidgets('shows drop warning card from StateSnapshot if drops happened before UI connected',
        (tester) async {
      tester.view.physicalSize = const Size(1280, 800);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.reset);

      final backend = FakeBackend();
      await tester.pumpWidget(ATCaptionApp(backend: backend));
      await tester.pumpAndSettle();

      backend.emitEvent(
        StateSnapshot(
          rx: 'transcribing',
          version: backend.version,
          settings: Map<String, dynamic>.from(backend.settingsState),
          messages: const [],
          queueDepth: 8,
          queueCapacity: 8,
          queueDropped: 5,
        ),
      );
      await tester.pump();
      await tester.pump();

      expect(find.byKey(const Key('daemon_buffer_bar')), findsNothing);
      expect(
        find.text('Processing blocked — daemon buffer full, 5 utterances dropped.'),
        findsOneWidget,
      );
    });
  });

  group('Transcript auto-scroll behavior', () {
    String longText(String tag) =>
        '$tag: Palo Alto Tower, Cessna 532 Sierra Lima is ten miles south with information Alpha, requesting full stop landing runway 31.';

    testWidgets('stays pinned to bottom through staggered bursts of tall messages',
        (tester) async {
      tester.view.physicalSize = const Size(1280, 800);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.reset);

      final backend = FakeBackend();
      await tester.pumpWidget(ATCaptionApp(backend: backend));
      await tester.pumpAndSettle();

      for (var i = 0; i < 25; i++) {
        backend.emitEvent(
          TranscriptFinal(
            id: 'm$i',
            utcStart: '2026-12-13T18:40:00Z',
            text: longText('Msg $i'),
          ),
        );
        await tester.pump(const Duration(milliseconds: 50));
      }
      await tester.pumpAndSettle();

      final scrollable = tester.state<ScrollableState>(
        find.descendant(
          of: find.byKey(const Key('transcript_feed')),
          matching: find.byType(Scrollable),
        ),
      );
      final pos = scrollable.position;
      expect(pos.maxScrollExtent - pos.pixels, lessThanOrEqualTo(1.0));
      expect(find.textContaining('Msg 24', findRichText: true), findsOneWidget);
      expect(find.text('NEW'), findsNothing);
    });

    testWidgets('manual drag up unpins; LATEST re-pins and resumes auto-scroll',
        (tester) async {
      tester.view.physicalSize = const Size(1280, 800);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.reset);

      final initial = List<Map<String, dynamic>>.generate(
        15,
        (i) => {
          'id': 'seed_$i',
          'utc_start': '2026-12-13T18:40:00Z',
          'text': longText('Seed $i'),
          'is_ownship': false,
          'latency_ms': 180,
        },
      );
      final backend = FakeBackend(initialMessages: initial);
      await tester.pumpWidget(ATCaptionApp(backend: backend));
      await tester.pumpAndSettle();

      // Drag downward (content moves down, scrolling upward into history).
      await tester.drag(find.byKey(const Key('transcript_feed')), const Offset(0, 350));
      await tester.pumpAndSettle();

      backend.emitEvent(
        TranscriptFinal(
          id: 'm_unpinned',
          utcStart: '2026-12-13T18:41:00Z',
          text: longText('UnpinnedMsg'),
        ),
      );
      await tester.pumpAndSettle();

      final scrollable = tester.state<ScrollableState>(
        find.descendant(
          of: find.byKey(const Key('transcript_feed')),
          matching: find.byType(Scrollable),
        ),
      );
      expect(
        scrollable.position.maxScrollExtent - scrollable.position.pixels,
        greaterThan(60.0),
      );
      expect(find.text('NEW'), findsOneWidget);

      await tester.tap(find.byKey(const Key('latest_button')));
      await tester.pumpAndSettle();

      expect(find.textContaining('UnpinnedMsg', findRichText: true), findsOneWidget);
      expect(find.text('LATEST'), findsOneWidget);

      backend.emitEvent(
        TranscriptFinal(
          id: 'm_repinned',
          utcStart: '2026-12-13T18:42:00Z',
          text: longText('RepinnedMsg'),
        ),
      );
      await tester.pumpAndSettle();

      expect(
        scrollable.position.maxScrollExtent - scrollable.position.pixels,
        lessThanOrEqualTo(1.0),
      );
      expect(find.textContaining('RepinnedMsg', findRichText: true), findsOneWidget);
    });

    testWidgets('stays pinned when card heights grow (font size increase)',
        (tester) async {
      tester.view.physicalSize = const Size(1280, 800);
      tester.view.devicePixelRatio = 1.0;
      addTearDown(tester.view.reset);

      final initial = List<Map<String, dynamic>>.generate(
        15,
        (i) => {
          'id': 'font_$i',
          'utc_start': '2026-12-13T18:40:00Z',
          'text': longText('FontMsg $i'),
          'is_ownship': false,
          'latency_ms': 180,
        },
      );
      final backend = FakeBackend(
        initialMessages: initial,
        initialSettings: const {'font_size_pt': 20},
      );
      await tester.pumpWidget(ATCaptionApp(backend: backend));
      await tester.pumpAndSettle();

      final biggerSettings = Map<String, dynamic>.from(backend.settingsState)
        ..['font_size_pt'] = 28;
      backend.emitEvent(
        StateSnapshot(
          rx: backend.rxState,
          version: backend.version,
          settings: biggerSettings,
          messages: initial,
        ),
      );
      await tester.pumpAndSettle();

      final scrollable = tester.state<ScrollableState>(
        find.descendant(
          of: find.byKey(const Key('transcript_feed')),
          matching: find.byType(Scrollable),
        ),
      );
      expect(
        scrollable.position.maxScrollExtent - scrollable.position.pixels,
        lessThanOrEqualTo(1.0),
      );
      expect(find.textContaining('FontMsg 14', findRichText: true), findsOneWidget);
    });
  });
}
