// Contract tests for the daemon↔UI IPC wire format (REQUIREMENTS §7.1).
//
// Parses the golden samples in `frontend/ipc/contract.json` — the same file
// the Python daemon test suite consumes — so both sides are held to one wire
// format. Mirrors frontend/daemon/tests/test_ipc_contract.py.
//
// Runs with `flutter test` once the project is scaffolded:
//   cd frontend/app && flutter create . --project-name atcaption_ui && flutter test

import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';

import 'package:atcaption_ui/ipc/contract.dart';

/// Canonical comparable form of a frame (jsonEncode of its contract fields).
String canon(Frame f) => jsonEncode(f.toJson());

List<Map<String, dynamic>> loadSamples() {
  final file = File('../ipc/contract.json'); // CWD = frontend/app
  final doc = jsonDecode(file.readAsStringSync()) as Map<String, dynamic>;
  // (runs outside a test() body — plain check, not expect())
  if (doc['version'] != contractVersion) {
    throw StateError('contract.json version ${doc['version']} != implemented $contractVersion');
  }
  return (doc['samples'] as List).cast<Map<String, dynamic>>();
}

void main() {
  final samples = loadSamples();

  group('golden samples', () {
    test('all parse', () {
      final frames = samples.map((s) => decodeFrame(jsonEncode(s))).toList();
      expect(frames.length, samples.length);
      expect(frames.length, greaterThanOrEqualTo(14));
    });

    test('round-trip is stable', () {
      for (final s in samples) {
        final once = decodeFrame(jsonEncode(s));
        final line = encodeFrame(once);
        expect(line.contains('\n'), isFalse, reason: 'one frame per line');
        final twice = decodeFrame(line);
        expect(canon(twice), canon(once));
      }
    });

    test('every frame type has a golden sample', () {
      final types = samples.map((s) => s['type'] as String).toSet();
      expect(types, eventTypes.union(commandTypes));
    });

    test('event and command type spaces are disjoint', () {
      expect(eventTypes.intersection(commandTypes), isEmpty);
    });
  });

  group('constructed frames round-trip', () {
    final frames = <Frame>[
      TranscriptPartial(id: 'a1', utcStart: '2026-12-11T12:34:52Z', text: 'hello', isOwnship: true),
      TranscriptFinal(id: 'a1', utcStart: '2026-12-11T12:34:52Z', text: 'hello.', latencyMs: 1234),
      TranscriptFinal(id: 'a2', utcStart: '2026-12-11T12:34:52Z', text: 'x'),
      Status(
        state: 'transcribing',
        detail: 'clip 3/5',
        queueDepth: 2,
        queueCapacity: 8,
        queueDropped: 1,
      ),
      Diagnostics(level: 'error', msg: 'alsa open failed'),
      StateSnapshot(
        rx: 'paused',
        version: 'deadbeef+model-v9',
        settings: {'font_size_pt': 24},
        messages: [
          {'id': 'a1', 'text': 'hello.'}
        ],
        queueDepth: 1,
        queueCapacity: 8,
        queueDropped: 3,
      ),
      Ack(cmd: 'pause'),
      Ack(cmd: 'set_location', ok: false, error: 'bad ident'),
      SetLocation.ident('KPAO'),
      SetLocation.geo(37.4611, -122.2061),
      SetHotwordRadius(50.0),
      SetSquelch(0.035),
      SetCallsign('N532SL'),
      SetLogging(true),
      SetFontSize(24),
      const Pause(),
      const Resume(),
      const GetState(),
    ];

    for (final f in frames) {
      test(f.type, () {
        final decoded = decodeFrame(encodeFrame(f));
        expect(canon(decoded), canon(f));
        expect(decoded.type, f.type);
      });
    }
  });

  group('rejection cases', () {
    Frame decode(String line) => decodeFrame(line);

    test('non-JSON', () => expect(() => decode('{oops'), throwsA(isA<ContractError>())));
    test('non-object', () => expect(() => decode('[1,2,3]'), throwsA(isA<ContractError>())));
    test('empty line', () => expect(() => decode('   '), throwsA(isA<ContractError>())));

    for (final v in <Object?>[0, 2, '1', null, true]) {
      test('wrong contract version $v', () {
        expect(
          () => decode(jsonEncode({'v': v, 'type': 'pause'})),
          throwsA(isA<ContractError>()),
        );
      });
    }

    test('unknown type', () {
      expect(
        () => decode(jsonEncode({'v': contractVersion, 'type': 'fly_away'})),
        throwsA(isA<ContractError>()),
      );
    });

    test('missing required field', () {
      expect(
        () => decode(jsonEncode({
          'v': contractVersion,
          'type': 'transcript.partial',
          'id': 'x',
          'utc_start': '2026-12-11T12:00:00Z',
        })),
        throwsA(isA<ContractError>()),
      );
    });

    test('non-bool flag (int 1 rejected)', () {
      expect(
        () => decode(jsonEncode({
          'v': contractVersion,
          'type': 'transcript.partial',
          'id': 'x',
          'utc_start': '2026-12-11T12:00:00Z',
          'text': 't',
          'is_ownship': 1,
        })),
        throwsA(isA<ContractError>()),
      );
    });

    test('bad utc (no Z suffix)', () {
      expect(
        () => decode(jsonEncode({
          'v': contractVersion,
          'type': 'transcript.partial',
          'id': 'x',
          'utc_start': '2026-12-11 12:00:00Z'.replaceAll('Z', ''),
          'text': '',
        })),
        throwsA(isA<ContractError>()),
      );
    });

    test('bad utc (not a date)', () {
      expect(
        () => decode(jsonEncode({
          'v': contractVersion,
          'type': 'transcript.partial',
          'id': 'x',
          'utc_start': 'not-a-dateZ',
          'text': '',
        })),
        throwsA(isA<ContractError>()),
      );
    });

    test('invalid status state', () {
      expect(
        () => decode(jsonEncode({'v': contractVersion, 'type': 'status', 'state': 'vibing', 'detail': ''})),
        throwsA(isA<ContractError>()),
      );
    });

    test('set_location: neither form', () {
      expect(
        () => decode(jsonEncode({'v': contractVersion, 'type': 'set_location'})),
        throwsA(isA<ContractError>()),
      );
    });

    test('set_location: both forms', () {
      expect(
        () => decode(jsonEncode({
          'v': contractVersion,
          'type': 'set_location',
          'ident': 'KPAO',
          'lat': 1.0,
          'lon': 2.0,
        })),
        throwsA(isA<ContractError>()),
      );
    });

    test('set_location: out-of-range coords', () {
      expect(
        () => decode(jsonEncode({'v': contractVersion, 'type': 'set_location', 'lat': 999.0, 'lon': 0.0})),
        throwsA(isA<ContractError>()),
      );
    });

    test('set_hotword_radius: nonpositive', () {
      expect(
        () => decode(jsonEncode({'v': contractVersion, 'type': 'set_hotword_radius', 'nm': 0})),
        throwsA(isA<ContractError>()),
      );
    });

    test('set_squelch: negative', () {
      expect(
        () => decode(jsonEncode({'v': contractVersion, 'type': 'set_squelch', 'threshold': -0.1})),
        throwsA(isA<ContractError>()),
      );
    });

    for (final bad in <Object?>[0, -4, 24.5, true]) {
      test('set_font_size: invalid pt $bad', () {
        expect(
          () => decode(jsonEncode({'v': contractVersion, 'type': 'set_font_size', 'pt': bad})),
          throwsA(isA<ContractError>()),
        );
      });
    }

    test('ack: unknown cmd', () {
      expect(
        () => decode(jsonEncode({'v': contractVersion, 'type': 'ack', 'cmd': 'explode', 'ok': true})),
        throwsA(isA<ContractError>()),
      );
    });
  });

  group('conventions', () {
    test('lenient reader ignores unknown fields', () {
      final f = decodeFrame(jsonEncode({'v': contractVersion, 'type': 'pause', 'future_field': {'a': true}}));
      expect(f, isA<Pause>());
    });

    test('encoder emits only contract fields', () {
      final d = jsonDecode(
        encodeFrame(TranscriptPartial(id: 'x', utcStart: '2026-12-11T12:00:00Z', text: 't')),
      ) as Map<String, dynamic>;
      expect(d.keys.toSet(), {'v', 'type', 'id', 'utc_start', 'text', 'is_ownship'});
    });

    test('null-valued fields are omitted', () {
      final identOnly = jsonDecode(encodeFrame(SetLocation.ident('KPAO'))) as Map<String, dynamic>;
      expect(identOnly.containsKey('lat'), isFalse);
      expect(identOnly.containsKey('lon'), isFalse);

      final noLatency = jsonDecode(
        encodeFrame(TranscriptFinal(id: 'x', utcStart: '2026-12-11T12:00:00Z', text: 't')),
      ) as Map<String, dynamic>;
      expect(noLatency.containsKey('latency_ms'), isFalse);
    });

    test('queue telemetry validation rejects invalid bounds', () {
      for (final bad in <Map<String, dynamic>>[
        {'v': contractVersion, 'type': 'status', 'state': 'listening', 'detail': '', 'queue_depth': -1},
        {'v': contractVersion, 'type': 'status', 'state': 'listening', 'detail': '', 'queue_capacity': 0},
        {'v': contractVersion, 'type': 'state', 'rx': 'listening', 'version': 'v', 'settings': {}, 'messages': [], 'queue_dropped': -2},
      ]) {
        expect(() => decodeFrame(jsonEncode(bad)), throwsA(isA<ContractError>()));
      }
    });

    test('state gdl90 telemetry roundtrip and validation', () {
      final decoded = decodeFrame(encodeFrame(StateSnapshot(
        rx: 'listening',
        version: 'v',
        gdl90Available: true,
        gdl90TrafficCount: 5,
      ))) as StateSnapshot;
      expect(decoded.gdl90Available, isTrue);
      expect(decoded.gdl90TrafficCount, 5);

      for (final bad in <Map<String, dynamic>>[
        {'v': contractVersion, 'type': 'state', 'rx': 'listening', 'version': 'v', 'settings': {}, 'messages': [], 'gdl90_available': 1},
        {'v': contractVersion, 'type': 'state', 'rx': 'listening', 'version': 'v', 'settings': {}, 'messages': [], 'gdl90_traffic_count': -1},
      ]) {
        expect(() => decodeFrame(jsonEncode(bad)), throwsA(isA<ContractError>()));
      }
    });

    test('state hotwords roundtrip and validation', () {
      final decoded = decodeFrame(encodeFrame(StateSnapshot(
        rx: 'listening',
        version: 'v',
        hotwords: const HotwordSnapshot(
          version: 2,
          boost: 2.0,
          overlayId: 'ab12cd34ef56',
          staticAtc: <String>['roger'],
          staticAirlines: <String>['Cessna 172'],
          overlay: <String>['Palo Alto Airport'],
          callsign: 'N532SL',
        ),
      ))) as StateSnapshot;
      final hw = decoded.hotwords!;
      expect(hw.version, 2);
      expect(hw.boost, 2.0);
      expect(hw.overlayId, 'ab12cd34ef56');
      expect(hw.staticAtc, <String>['roger']);
      expect(hw.staticAirlines, <String>['Cessna 172']);
      expect(hw.overlay, <String>['Palo Alto Airport']);
      expect(hw.callsign, 'N532SL');
      expect(hw.staticCount, 2);
      expect(hw.dynamicCount, 2);
      // The key is optional: absent decodes to null.
      final without = decodeFrame(encodeFrame(StateSnapshot(rx: 'listening', version: 'v')))
          as StateSnapshot;
      expect(without.hotwords, isNull);

      for (final bad in <Map<String, dynamic>>[
        {'v': contractVersion, 'type': 'state', 'rx': 'listening', 'version': 'v', 'settings': {}, 'messages': [], 'hotwords': 'x'},
        {'v': contractVersion, 'type': 'state', 'rx': 'listening', 'version': 'v', 'settings': {}, 'messages': [], 'hotwords': {'static_atc': 'roger'}},
        {'v': contractVersion, 'type': 'state', 'rx': 'listening', 'version': 'v', 'settings': {}, 'messages': [], 'hotwords': {'overlay': [1]}},
        {'v': contractVersion, 'type': 'state', 'rx': 'listening', 'version': 'v', 'settings': {}, 'messages': [], 'hotwords': {'version': '2'}},
        {'v': contractVersion, 'type': 'state', 'rx': 'listening', 'version': 'v', 'settings': {}, 'messages': [], 'hotwords': {'callsign': 7}},
      ]) {
        expect(() => decodeFrame(jsonEncode(bad)), throwsA(isA<ContractError>()));
      }
    });
  });
}
