/// Tests for the cockpit status annunciators (header mic/tower lights) and the
/// matching Settings → Diagnostics status copy.
///
/// Semantics under test (fail-visible):
/// * `SubsystemStatus.unknown` — no daemon link → lights struck through,
///   copy says "UNKNOWN — no daemon link";
/// * audio `down` — daemon `rx: 'error'` (capture/STT failure) → mic struck
///   through, copy carries the daemon's detail;
/// * ADS-B `down` — GDL 90 feed offline (daemon stale-detection) → tower
///   struck through, copy "NO SIGNAL";
/// * GPS `down` — no fix (manual airport code fallback active) → pin struck
///   through, copy "UNAVAILABLE";
/// * `ok` — green, no slash; paused is a deliberate user state, not a fault.
library;

import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';

import 'package:atcaption_ui/ipc/client.dart';
import 'package:atcaption_ui/ipc/contract.dart';
import 'package:atcaption_ui/main.dart';
import 'package:atcaption_ui/state/cockpit_controller.dart';
import 'package:atcaption_ui/ui/status_indicators.dart';

class StatusFakeBackend implements AtcaptionBackend {
  StatusFakeBackend({ConnectionStatus status = ConnectionStatus.connected})
      : _conn = ConnectionUpdate(status, '/tmp/status-test.sock');

  final StreamController<Event> _events = StreamController<Event>.broadcast();
  final StreamController<ConnectionUpdate> _connection =
      StreamController<ConnectionUpdate>.broadcast();

  ConnectionUpdate _conn;
  final List<Command> sentCommands = <Command>[];

  final Map<String, dynamic> settingsState = <String, dynamic>{
    'location': 'KPAO',
    'location_name': 'Palo Alto Airport',
    'location_source': 'manual',
    'gps_available': true,
    'gps_lat': 37.4619,
    'gps_lon': -122.1062,
    'radius_nm': 50.0,
    'callsign': 'N532SL',
    'squelch': 0.02,
    'logging': true,
    'audio_device': 'plughw:2,0',
    'font_size_pt': 24,
  };

  // Mutable "current runtime state" — mirrors the real daemon, whose
  // get_state answers with the live rx/GDL 90 condition, not a fixed default.
  String rxState = 'listening';
  bool gdl90Available = true;
  int gdl90TrafficCount = 2;

  @override
  Stream<Event> get events => _events.stream;

  @override
  Stream<ConnectionUpdate> get connection => _connection.stream;

  @override
  ConnectionUpdate get currentConnection => _conn;

  @override
  String get endpointLabel => '/tmp/status-test.sock';

  void emitEvent(Event event) => _events.add(event);

  void emitConnection(ConnectionUpdate update) {
    _conn = update;
    _connection.add(update);
  }

  void emitState({String? rx, bool? gdl90, int? traffic}) {
    rxState = rx ?? rxState;
    gdl90Available = gdl90 ?? gdl90Available;
    gdl90TrafficCount = traffic ?? gdl90TrafficCount;
    _events.add(
      StateSnapshot(
        rx: rxState,
        version: 'test+model-v9',
        settings: Map<String, dynamic>.from(settingsState),
        messages: const [],
        gdl90Available: gdl90Available,
        gdl90TrafficCount: gdl90TrafficCount,
      ),
    );
  }

  @override
  Future<void> start() async {
    _connection.add(_conn);
    emitState();
  }

  @override
  Future<bool> send(Command command) async {
    sentCommands.add(command);
    if (!_conn.isConnected) return false;
    if (command is GetState) emitState();
    return true;
  }

  @override
  Future<void> dispose() async {
    await _events.close();
    await _connection.close();
  }
}

Future<StatusFakeBackend> pumpCockpit(
  WidgetTester tester, {
  Size size = const Size(1280, 800),
  ConnectionStatus status = ConnectionStatus.connected,
}) async {
  tester.view.physicalSize = size;
  tester.view.devicePixelRatio = 1.0;
  addTearDown(tester.view.reset);
  final backend = StatusFakeBackend(status: status);
  await tester.pumpWidget(ATCaptionApp(backend: backend));
  await tester.pumpAndSettle();
  return backend;
}

/// Broadcast-stream events reach the controller in a microtask — pure-Dart
/// tests must yield once after emitting before asserting.
Future<void> flush() => Future<void>.delayed(Duration.zero);

SubsystemStatus _lightStatus(WidgetTester tester, Key key) =>
    tester.widget<StatusLight>(find.byKey(key)).status;

void main() {
  group('controller status derivation', () {
    test('unknown without a daemon link; ok/down with live state', () async {
      final backend = StatusFakeBackend(status: ConnectionStatus.disconnected);
      final c = CockpitController(backend);
      addTearDown(c.dispose);

      expect(c.audioStatus, SubsystemStatus.unknown);
      expect(c.adsbStatus, SubsystemStatus.unknown);
      expect(c.gpsStatus, SubsystemStatus.unknown);
      expect(c.audioStatusText, 'UNKNOWN — no daemon link');
      expect(c.adsbStatusText, 'UNKNOWN — no daemon link');
      expect(c.gpsStatusText, 'UNKNOWN — no daemon link');

      backend.emitConnection(
        const ConnectionUpdate(ConnectionStatus.connected, '/tmp/status-test.sock'),
      );
      backend.emitState(gdl90: true, traffic: 5);
      await flush();
      expect(c.audioStatus, SubsystemStatus.ok);
      expect(c.audioStatusText, 'OK');
      expect(c.adsbStatus, SubsystemStatus.ok);
      expect(c.adsbStatusText, 'ONLINE (5 nearby)');
      expect(c.gpsStatus, SubsystemStatus.ok);
      expect(c.gpsStatusText, 'AVAILABLE');

      backend.emitEvent(Status(state: 'error', detail: 'capture failed: device busy'));
      await flush();
      expect(c.audioStatus, SubsystemStatus.down);
      expect(c.audioStatusText, 'ERROR — capture failed: device busy');
      // ADS-B and GPS health are independent of the audio chain.
      expect(c.adsbStatus, SubsystemStatus.ok);

      backend.emitState(gdl90: false);
      await flush();
      expect(c.adsbStatus, SubsystemStatus.down);
      expect(c.adsbStatusText, 'NO SIGNAL');

      backend.settingsState['gps_available'] = false;
      backend.emitState();
      await flush();
      expect(c.gpsStatus, SubsystemStatus.down);
      expect(c.gpsStatusText, 'UNAVAILABLE');
    });

    test('paused is a deliberate state, not an audio fault', () async {
      final backend = StatusFakeBackend();
      final c = CockpitController(backend);
      addTearDown(c.dispose);

      backend.emitState(rx: 'paused');
      await flush();
      expect(c.isPaused, isTrue);
      expect(c.audioStatus, SubsystemStatus.ok);
      expect(c.audioStatusText, 'OK');
    });

    test('rx error without detail still reports ERROR', () async {
      final backend = StatusFakeBackend();
      final c = CockpitController(backend);
      addTearDown(c.dispose);

      backend.emitEvent(Status(state: 'error', detail: ''));
      await flush();
      expect(c.audioStatus, SubsystemStatus.down);
      expect(c.audioStatusText, 'ERROR');
    });
  });

  group('header annunciators', () {
    testWidgets('healthy system: both lights present, ok, no slash painted',
        (tester) async {
      await pumpCockpit(tester);

      expect(find.byKey(const Key('status_indicators')), findsOneWidget);
      expect(_lightStatus(tester, const Key('status_gps_indicator')),
          SubsystemStatus.ok);
      expect(_lightStatus(tester, const Key('status_audio_indicator')),
          SubsystemStatus.ok);
      expect(_lightStatus(tester, const Key('status_adsb_indicator')),
          SubsystemStatus.ok);
      expect(
        find.descendant(
          of: find.byKey(const Key('status_gps_indicator')),
          matching: find.byType(CustomPaint),
        ),
        findsNothing,
        reason: 'ok lights carry no slash',
      );
      expect(
        find.descendant(
          of: find.byKey(const Key('status_adsb_indicator')),
          matching: find.byType(CustomPaint),
        ),
        findsNothing,
      );
    });

    testWidgets('audio error strikes the mic; radio feed loss strikes the tower',
        (tester) async {
      final backend = await pumpCockpit(tester);

      backend.emitEvent(Status(state: 'error', detail: 'capture failed: no card'));
      await tester.pumpAndSettle();
      expect(_lightStatus(tester, const Key('status_audio_indicator')),
          SubsystemStatus.down);
      expect(
        find.descendant(
          of: find.byKey(const Key('status_audio_indicator')),
          matching: find.byType(CustomPaint),
        ),
        findsOneWidget,
        reason: 'down light paints the slash',
      );
      expect(_lightStatus(tester, const Key('status_adsb_indicator')),
          SubsystemStatus.ok);

      backend.emitState(rx: 'listening', gdl90: false);
      await tester.pumpAndSettle();
      expect(_lightStatus(tester, const Key('status_adsb_indicator')),
          SubsystemStatus.down);
      expect(_lightStatus(tester, const Key('status_audio_indicator')),
          SubsystemStatus.ok);
    });

    testWidgets('GPS fix loss strikes the pin, leaves ADS-B and mic green',
        (tester) async {
      final backend = await pumpCockpit(tester);

      backend.settingsState['gps_available'] = false;
      backend.emitState();
      await tester.pumpAndSettle();

      expect(_lightStatus(tester, const Key('status_gps_indicator')),
          SubsystemStatus.down);
      expect(
        find.descendant(
          of: find.byKey(const Key('status_gps_indicator')),
          matching: find.byType(CustomPaint),
        ),
        findsOneWidget,
        reason: 'down light paints the slash',
      );
      expect(_lightStatus(tester, const Key('status_adsb_indicator')),
          SubsystemStatus.ok);
      expect(_lightStatus(tester, const Key('status_audio_indicator')),
          SubsystemStatus.ok);
    });

    testWidgets('lights order left to right: GPS, ADS-B, mic', (tester) async {
      await pumpCockpit(tester);

      double xOf(Key key) => tester.getTopLeft(find.byKey(key)).dx;
      final gps = xOf(const Key('status_gps_indicator'));
      final adsb = xOf(const Key('status_adsb_indicator'));
      final mic = xOf(const Key('status_audio_indicator'));
      expect(gps < adsb, isTrue, reason: 'GPS sits left of ADS-B');
      expect(adsb < mic, isTrue, reason: 'ADS-B sits left of the mic');
    });

    testWidgets('daemon link loss → all lights unknown (struck through)',
        (tester) async {
      final backend = await pumpCockpit(tester);

      backend.emitConnection(
        const ConnectionUpdate(ConnectionStatus.disconnected, '/tmp/status-test.sock'),
      );
      await tester.pumpAndSettle();

      expect(_lightStatus(tester, const Key('status_audio_indicator')),
          SubsystemStatus.unknown);
      expect(_lightStatus(tester, const Key('status_adsb_indicator')),
          SubsystemStatus.unknown);
      expect(_lightStatus(tester, const Key('status_gps_indicator')),
          SubsystemStatus.unknown);
    });

    testWidgets('tapping a light opens Settings on the Diagnostics tab',
        (tester) async {
      await pumpCockpit(tester);

      await tester.tap(find.byKey(const Key('status_adsb_indicator')));
      await tester.pumpAndSettle();

      // Diagnostics-tab-only content is on screen.
      expect(find.byKey(const Key('diag_audio_status')), findsOneWidget);
      expect(find.byKey(const Key('diag_gdl90_status')), findsOneWidget);
    });

    testWidgets('lights render in compact (800×480 kiosk) layout',
        (tester) async {
      await pumpCockpit(tester, size: const Size(800, 480));
      expect(find.byKey(const Key('status_gps_indicator')), findsOneWidget);
      expect(find.byKey(const Key('status_audio_indicator')), findsOneWidget);
      expect(find.byKey(const Key('status_adsb_indicator')), findsOneWidget);
    });
  });

  group('settings diagnostics copy', () {
    testWidgets('audio + radio rows track the live status', (tester) async {
      final backend = await pumpCockpit(tester);

      await tester.tap(find.byKey(const Key('settings_button')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('tab_diagnostics')));
      await tester.pumpAndSettle();

      expect(find.text('Audio Capture'), findsOneWidget);
      expect(find.text('OK'), findsWidgets);
      expect(find.text('ONLINE (2 nearby)'), findsOneWidget);

      backend.emitEvent(Status(state: 'error', detail: 'capture failed: no card'));
      // rx stays 'error' in the snapshot so the detail survives the state
      // refresh (snapshots clear rxDetail only when rx != 'error').
      backend.emitState(rx: 'error', gdl90: false);
      await tester.pumpAndSettle();

      expect(find.text('ERROR — capture failed: no card'), findsOneWidget);
      expect(find.text('NO SIGNAL'), findsOneWidget);
    });

    testWidgets('opening Diagnostics while already down renders down copy',
        (tester) async {
      // Order matters: the sheet's initState fires refreshState() → GetState,
      // and the fake must answer with the CURRENT (down) state — like the real
      // daemon — instead of clobbering it with a healthy default.
      final backend = await pumpCockpit(tester);

      backend.emitEvent(Status(state: 'error', detail: 'capture failed: no card'));
      backend.emitState(rx: 'error', gdl90: false);
      await tester.pumpAndSettle();

      await tester.tap(find.byKey(const Key('settings_button')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('tab_diagnostics')));
      await tester.pumpAndSettle();

      expect(find.text('ERROR — capture failed: no card'), findsOneWidget);
      expect(find.text('NO SIGNAL'), findsOneWidget);
    });

    testWidgets('rows say UNKNOWN when the daemon link is down', (tester) async {
      final backend = await pumpCockpit(tester);

      backend.emitConnection(
        const ConnectionUpdate(ConnectionStatus.disconnected, '/tmp/status-test.sock'),
      );
      await tester.pumpAndSettle();

      await tester.tap(find.byKey(const Key('settings_button')));
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const Key('tab_diagnostics')));
      await tester.pumpAndSettle();

      expect(find.text('UNKNOWN — no daemon link'), findsNWidgets(3));
    });
  });
}